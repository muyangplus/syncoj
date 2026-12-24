# 冒烟用的"考试机"：真 systemd + 系统自带 Python。默认 Ubuntu 20.04（NOI Linux 2.0 的底座，systemd 245、Python 3.8.10）。
# 由 scripts/smoke_systemd245.py 构建并以 --privileged 运行，PID 1 是 systemd。
# curl：评测机一键安装（install.sh）要它下载评测机程序。
ARG UBUNTU=20.04
FROM ubuntu:${UBUNTU}
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends systemd systemd-sysv python3 procps curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && systemctl mask systemd-logind.service getty.target console-getty.service
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
