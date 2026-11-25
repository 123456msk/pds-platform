"""Stop subprocess groups owned by this backend or an inference worker."""
import os
import signal
import subprocess


def stop_process(process: subprocess.Popen):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        # TerminateProcess only stops the direct child and skips its exit hooks.
        # Kill the tree while its root PID still identifies its descendants.
        result = subprocess.run(
            ['taskkill', '/PID', str(process.pid), '/T', '/F'],
            capture_output=True, check=False, timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW)
        if result.returncode and process.poll() is None:
            raise RuntimeError(f'无法停止子进程树 PID {process.pid}，请检查进程权限')
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == 'nt':
            process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.wait(timeout=10)
