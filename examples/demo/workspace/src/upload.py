"""上传模块（演示用的起始代码，故意带一个 bug）。"""


def upload(fileobj):
    """把文件读成字节串。空文件应该返回 b''，现在返回 None。"""
    data = fileobj.read()
    if not data:
        return None
    return data
