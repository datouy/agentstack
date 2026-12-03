"""前端资源包：`index.html` 由 `replaykit.view.index_html()` 读取。

单独建包而不是放在 `replaykit/` 根目录，是为了让 `importlib.resources.files`
在「已 pip 安装」和「python run.py 直接跑源码」两种情况下都能定位到资源。
"""
