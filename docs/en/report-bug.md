# Reporting a bug

For anyone who runs into a problem while using AlgoGauge: what to check first, how to collect information, and where to report it. To change the code, see [`../../CONTRIBUTING.md`](../../CONTRIBUTING.md) (Chinese).

If a contest is running, save the contest first: replacing a machine, giving extra time and submitting code by hand are in [`exam-day.md`](exam-day.md). Report afterwards.

## Where to report

| Situation | Where |
|---|---|
| Something does not work, a result is wrong, a document is wrong | [Report a bug](https://github.com/muyangplus/algogauge/issues/new?template=bug.yml) |
| A feature is missing or something is awkward to use | [Suggest a change](https://github.com/muyangplus/algogauge/issues/new?template=feature.yml) |
| A security problem, such as bypassing login or reading someone else's code or keys | [Private report](https://github.com/muyangplus/algogauge/security/advisories/new), never a public issue; see [`../../SECURITY.md`](../../SECURITY.md) (Chinese) |

## Before you report

1. Check the troubleshooting tables: [`operate.md`](operate.md) for machines that do not connect or have no heartbeat, [`install-agent.md`](install-agent.md) for installing the agent, [`judge.md`](judge.md) for judging.
2. Read [`../../CHANGELOG.md`](../../CHANGELOG.md) (Chinese): a version newer than yours may already have the fix.
3. Search the [existing issues](https://github.com/muyangplus/algogauge/issues?q=is%3Aissue). If yours is there, add your details to it.

## Collect information

1. In the admin interface: avatar at the top right → 「复制诊断信息」 (Copy diagnostics). It holds the version, the environment, the update settings and counts, with no personal names, contest names or addresses. If the admin interface does not open, write down the AlgoGauge version, the operating system and the Python version.
2. Get the log for the part that fails, and cut out a few dozen lines around the failure:

   | What fails | Log |
   |---|---|
   | Server | The window running `algogauge-server serve`; for a systemd service, `journalctl -u algogauge-server -n 100 --no-pager` |
   | Contestant machine | `journalctl -u algogauge-agent -n 100 --no-pager` and `/var/lib/algogauge/agent.log` |
   | Contestant machine that cannot enroll | `journalctl -u algogauge-agent-enroll.service -n 100 --no-pager` |
   | Judge worker on the server itself | `logs/judge-local.log` in the data directory |
   | Linux judge worker | `journalctl -u algogauge-judge -n 100 --no-pager` |
   | Windows judge worker | `%ProgramData%\AlgoGauge\judge\judge.log` |
   | Admin interface or contestant page | Press F12 in the browser and copy the red errors under “Console” |

3. Write down the page you started from, what you clicked in order, what you expected and what you saw. If it can be repeated, say whether it happens every time or only sometimes.

## Before you post

⚠️ Issues are public, and others may have seen one even if you delete it later. Remove these first:

- Contestants' names, player numbers and code; rosters and scores in screenshots.
- Passwords, access tokens, pairing codes, enrollment keys, and any file from `.key/`.
- Statements and test data for contests that have not taken place.
- Server addresses and machine names you do not want to make public.

If reproducing the problem needs data, make a small sample instead of uploading the real contest files.
