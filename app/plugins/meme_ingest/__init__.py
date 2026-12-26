"""从 B 站 / 本地文件夹 / 网盘图包把表情素材安全入库的可复用工具链。

已实现模块：
- ``safety``  : 格式白名单、体积上限、路径与域名校验、目录扫描
- ``hashing`` : 感知哈希（dHash）、纯色/过渡帧判定、帧去重器
- ``bili``    : BV 解析、封面下载、playurl 取流与视频下载
- ``frames``  : ffmpeg 抽帧 / 动图逐帧解码 + 间隔采样

尚未接线（曾被 ``__all__`` 提前导出，导致任何 import 都 ModuleNotFoundError）：
- ``service`` : 串起缓存目录、meme 库写入与 manifest 报告
- ``tools``   : 注册给 Planner 的工具
- ``pan``     : 百度网盘分享链接解析
"""

__all__: list[str] = []
