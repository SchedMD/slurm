############################################################################
# Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
############################################################################
"""Test a TLS RPC larger than the input buffer completes in two reads.

A TLS RPC must complete when its record is larger than the connection
input buffer and the daemon reads that record in two pieces.

conmgr starts each connection input buffer at 4096 bytes
(BUFFER_START_SIZE in src/conmgr/mgr.h). tls_g_recv() copies at most that
many plaintext bytes out of one TLS record. When the record is longer, the
rest stays inside s2n, and the watch loop then waits for more bytes on a
socket that is already empty. The client sits in its receive until
MessageTimeout. Issue 51305.

The proxy makes that byte schedule certain. It forwards the client's TLS
records unchanged, except an application record whose payload cannot fit
in the 4096-byte buffer. That record is dripped in 2048-byte pieces, and
each piece is held until slurmctld has read the one before it. A piece of
4096 bytes or more would grow the buffer on the blocked decrypt, and the
completing read would then have room for the whole plaintext. A small
submit through the same proxy runs first. It never produces a record that
large, so a broken proxy fails there instead of looking like this bug.

The large submit is allowed 20 seconds. A healthy reply returns
immediately. The stalled connection would otherwise sit for MessageTimeout.
"""

import shlex
import socket
import threading
import time

import pytest

import atf

# src/conmgr/mgr.h BUFFER_START_SIZE. tls_handle_decrypt() will not grow
# con->in past this when the ciphertext just read is smaller than it.
BUFFER_START_SIZE = 4096
# TLS 1.3 AES-GCM: 16-byte tag plus the inner content-type byte.
TLS_RECORD_OVERHEAD = 17
# Payload of a record whose plaintext is longer than the input buffer.
MIN_SPLIT_PAYLOAD = BUFFER_START_SIZE + TLS_RECORD_OVERHEAD + 1
# Each piece of the record. A larger piece makes tls_handle_decrypt()
# grow con->in before s2n has the whole record, and the completing read
# then has room for every plaintext byte.
CHUNK_BYTES = 2048
TLS_HEADER_LEN = 5
TLS_APPLICATION_DATA = 23
# Long enough for decrypt to run and park before the tail is written.
HOLD_AFTER_READ = 0.2
READ_WAIT = 5
# A completed submit returns at once. This only bounds the hang.
SUBMIT_TIMEOUT = 20
# Packed with the job, this is one TLS record larger than the input buffer
# and smaller than s2n's default fragment, so it stays a single record.
SCRIPT_PAD_BYTES = 6000


@pytest.fixture(scope="module", autouse=True)
def setup():
    atf.require_tls()
    atf.require_slurm_running()


def _recv_queue(local_port, peer_port):
    """Unread byte count on the slurmctld socket, or None if it is absent."""
    for proc in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(proc, encoding="ascii") as fp:
                lines = fp.read().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            local_p = int(fields[1].split(":")[1], 16)
            remote_p = int(fields[2].split(":")[1], 16)
            if local_p == local_port and remote_p == peer_port:
                return int(fields[4].split(":")[1], 16)
    return None


class _RecordSplitProxy:
    """TCP proxy that splits one oversized TLS application record in two."""

    def __init__(self, upstream_host, upstream_port):
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.splits = 0
        self.error = None
        self._stop = threading.Event()
        self._listen = None
        self._thread = None
        self.port = None

    def start(self):
        """Listen on the controller's address and a free port."""
        info = socket.getaddrinfo(self.upstream_host, None, type=socket.SOCK_STREAM)[0]
        family = info[0]
        bind_ip = info[4][0]
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((bind_ip, 0))
        except OSError as err:
            sock.close()
            pytest.fail(
                f"proxy could not bind {bind_ip}: {err}. "
                "The test has to sit on the address sbatch connects to"
            )
        sock.listen(2)
        sock.settimeout(0.5)
        self._listen = sock
        self.port = sock.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def stop(self):
        """Stop accepting and wait for the accept thread to leave."""
        self._stop.set()
        if self._listen is not None:
            self._listen.close()
        if self._thread is not None:
            self._thread.join(timeout=READ_WAIT)

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                client, _ = self._listen.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle(client)
            except Exception as err:
                if not self.error:
                    self.error = str(err)

    def _handle(self, client):
        upstream = socket.create_connection(
            (self.upstream_host, self.upstream_port), timeout=10
        )
        for sock in (client, upstream):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(None)
        copier = threading.Thread(
            target=self._pump, args=(upstream, client), daemon=True
        )
        copier.start()
        try:
            self._pump_client(client, upstream)
        finally:
            for sock in (client, upstream):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            copier.join(timeout=READ_WAIT)

    def _pump(self, src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            return

    def _pump_client(self, client, upstream):
        pending = b""
        try:
            while True:
                data = client.recv(65536)
                if not data:
                    break
                pending += data
                pending = self._forward_records(upstream, pending)
        except OSError:
            return

    def _forward_records(self, upstream, pending):
        while len(pending) >= TLS_HEADER_LEN:
            payload_len = int.from_bytes(pending[3:5], "big")
            total = TLS_HEADER_LEN + payload_len
            if len(pending) < total:
                break
            record = pending[:total]
            pending = pending[total:]
            content_type = record[0]
            if (
                content_type == TLS_APPLICATION_DATA
                and payload_len >= MIN_SPLIT_PAYLOAD
            ):
                self._split_record(upstream, record)
            else:
                upstream.sendall(record)
        return pending

    def _split_record(self, upstream, record):
        """Drip the record in pieces smaller than the input buffer.

        The pause between pieces is load-bearing. The next piece has to
        arrive only after tls_handle_decrypt() has copied the previous
        one into s2n and returned. A piece of BUFFER_START_SIZE or more
        grows con->in on that call, and the completing read then has room
        for the whole plaintext.
        """
        offset = 0
        while offset < len(record):
            end = min(offset + CHUNK_BYTES, len(record))
            upstream.sendall(record[offset:end])
            offset = end
            if offset < len(record):
                self._wait_until_read(upstream)
                time.sleep(HOLD_AFTER_READ)
        self.splits += 1

    def _wait_until_read(self, upstream):
        peer_port = upstream.getpeername()[1]
        local_port = upstream.getsockname()[1]
        deadline = time.monotonic() + READ_WAIT
        while time.monotonic() < deadline:
            queued = _recv_queue(peer_port, local_port)
            if queued == 0:
                return
            time.sleep(0.01)
        raise RuntimeError(
            "slurmctld did not read the first part of the TLS record "
            f"within {READ_WAIT}s"
        )


def _controller_port():
    return int(str(atf.properties["slurmctld_port"]).split("-")[0])


def _write_client_conf(port):
    """slurm.conf for sbatch only: same controller, proxy port.

    SlurmctldPort is a string key, and a later value replaces an earlier
    one, so the line after the include wins. SlurmctldHost is not repeated
    here; a second copy would be another controller.
    """
    real_conf = f"{atf.properties['slurm-config-dir']}/slurm.conf"
    path = str(atf.module_tmp_path / "proxy_slurm.conf")
    atf.run_command(
        f"cat > {shlex.quote(path)}",
        input=f"include {real_conf}\nSlurmctldPort={port}\n",
        fatal=True,
        quiet=True,
    )
    return path


def _submit(conf, args):
    return atf.run_command(
        "sbatch -o /dev/null --time=1 --export=NONE " + args,
        timeout=SUBMIT_TIMEOUT,
        env_vars=f"SLURM_CONF={shlex.quote(conf)}",
    )


@pytest.mark.xfail(
    atf.get_version("sbin/slurmctld") < (26, 11, 2),
    reason="Issue 51305: TLS record larger than the input buffer hangs, fixed in 26.11.2",
)
def test_partial_tls_record_still_delivers_the_rpc(tmp_path):
    """A submit larger than the input buffer still gets a job id.

    The small submit is the same path with no record split. The large
    submit is the one whose record is delivered in two reads.
    """
    host = atf.properties["slurmctld_host"]
    proxy = _RecordSplitProxy(host, _controller_port())
    proxy.start()
    try:
        conf = _write_client_conf(proxy.port)

        small = _submit(conf, "--job-name=t166_5_small --wrap=true")
        assert not proxy.error, proxy.error
        assert proxy.splits == 0, (
            "the small submit produced a TLS record larger than the "
            f"input buffer ({proxy.splits} split)"
        )
        assert small["exit_code"] == 0 and "Submitted batch job" in small["stdout"], (
            "small submit through the proxy should be answered, "
            f"exit {small['exit_code']}: {small['stderr'] or small['stdout']}"
        )

        script = tmp_path / "big.sh"
        pad = "# pad\n" * (SCRIPT_PAD_BYTES // 6)
        atf.make_bash_script(str(script), pad + "true\n")
        before = proxy.splits
        large = _submit(conf, f"--job-name=t166_5_big {shlex.quote(str(script))}")
        assert not proxy.error, proxy.error
        assert proxy.splits > before, (
            "the large submit never sent a TLS record bigger than the "
            f"{BUFFER_START_SIZE}-byte connection input buffer"
        )
        assert large["exit_code"] == 0 and "Submitted batch job" in large["stdout"], (
            "a submit whose TLS record is larger than the connection "
            "input buffer and arrives in two reads should still get a "
            f"reply, exit {large['exit_code']}: "
            f"{large['stderr'] or large['stdout']}"
        )
    finally:
        proxy.stop()
