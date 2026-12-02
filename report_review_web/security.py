import os


class DataLock:
    def __init__(self, directory):
        self.path = directory / "service.lock"
        self.stream = None

    def __enter__(self):
        try:
            self.stream = self.path.open("a+b")
            self.stream.seek(0)
            if not self.stream.read(1):
                self.stream.write(b"0")
                self.stream.flush()
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if self.stream:
                self.stream.close()
            raise ValueError("同一数据目录已有审核服务运行，请只使用一个Uvicorn worker") from error
        return self

    def __exit__(self, *arguments):
        if self.stream:
            self.stream.close()
