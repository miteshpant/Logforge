# Logforge Collector

Vector, run by a supervisor that Logforge's fleet manages. The supervisor
enrolls the host, sends heartbeats, applies the configuration its group is
given (validated first), restarts Vector if it crashes, and stops it when
the collector is revoked. See [docs/fleet.md](../../docs/fleet.md).

- `logforge_collector.py`: the supervisor (Python 3.8+, standard library only)
- `logforge-collector.service`: its systemd unit
- `install.sh`: installs both and enrolls the host
