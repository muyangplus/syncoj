"""把命令名换成 algogauge-*（ADR-0025）。其余配置都在 pyproject.toml。

为什么不直接改 pyproject.toml：0.14.0 及以前的自更新拿它和旧的逐字比较，除版本号外差一个字就
联网跑一遍 pip。连不上 PyPI 的服务端装不上；Windows 上 pip 还换不掉正在运行的 syncoj-server.exe。
所以那份文件里的命令仍写旧名字，装的时候以这里为准；自更新上来的由 ``commands.py`` 补上新命令。

``license`` 的表写法同理先不改：setuptools 说 2027-02-18 起不再支持，但到期后默认仍只是警告
（84.2.1 的 ``warnings.py``：设了 ``SETUPTOOLS_ENFORCE_DEPRECATION`` 才报错）；字符串写法又要
setuptools 77+，Python 3.8 装不上。哪天新版 setuptools 真删了它，再把那一行整个去掉。
"""

from setuptools import Distribution, setup


class AlgoGauge(Distribution):
    def parse_config_files(self, *args, **kwargs):
        super().parse_config_files(*args, **kwargs)
        self.entry_points = {
            "console_scripts": [
                "algogauge-server = syncoj_server.cli:main",
                "algogauge-judge = syncoj_server.judging.worker:main",
            ]
        }


setup(distclass=AlgoGauge)
