"""不许别的网页把算衡放进框架（§6.5）。"""

from __future__ import annotations

import pytest

from conftest import sha256_of
from test_builtin_judge import submit
from test_manual_submit import PATH, url
from test_version_diff import V1, version_ids


@pytest.mark.parametrize("path, status", [
    ("/healthz", 200), ("/docs", 200), ("/api/v1/admin/contests", 401), ("/api/v1/nope", 404),
])
def test_所有响应都带禁止嵌入的头(client, path, status) -> None:
    response = client.get(path)
    assert response.status_code == status
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"


def test_下载的头与内容照旧(client, admin_headers, contest, enrolled) -> None:
    submit(client, enrolled, {PATH: V1})
    version = version_ids(client, admin_headers, contest)[sha256_of(V1)]
    response = client.get(url(contest, "judge/versions/%d/content" % version), headers=admin_headers)
    assert response.status_code == 200 and response.content == V1
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["x-frame-options"] == "DENY"
