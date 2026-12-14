"""Push ke browser (SSE): modul lain mengubah data lewat API -> halaman SCM yang terbuka memuat ulang.

shortcut: antrean di memori satu proses, jadi wajib 1 worker; pakai Redis pub/sub kalau perlu banyak worker.
"""
import json
import queue
import threading

_subscribers = set()
_lock = threading.Lock()


def publish(event):
    data = json.dumps(event)
    with _lock:
        for q in _subscribers:
            q.put(data)


def stream(heartbeat=15):
    """Generator teks SSE untuk satu tab browser. Heartbeat menjaga koneksi (ngrok) & mendeteksi tab ditutup."""
    q = queue.Queue()
    with _lock:
        _subscribers.add(q)
    try:
        yield "retry: 3000\n\n"
        while True:
            try:
                yield f"data: {q.get(timeout=heartbeat)}\n\n"
            except queue.Empty:
                yield ": ping\n\n"
    finally:  # tab ditutup: tulis berikutnya gagal -> generator ditutup -> berhenti berlangganan
        with _lock:
            _subscribers.discard(q)
