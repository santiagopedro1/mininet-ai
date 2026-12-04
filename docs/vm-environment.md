# Development VM

The disposable VirtualBox VM uses **`bento/fedora-43` version `202511.16.0`**
and keeps the existing `/vagrant` project mount, 4 GiB RAM, and two CPUs.
Vagrant selects the host architecture automatically (tested on **amd64**).
Ollama and model weights are not bundled.

The application uses an isolated, uv-managed Python 3.14 environment at
`/home/vagrant/.venvs/mininet-ai`, with the locked PyPI Mininet dependency.
Distro packages supply the native `mn`, `mnexec`, OVS, and test controller.
The venv, interpreter, caches, live databases and control sockets stay
guest-local. `scripts/vm-run.sh` still selects the same environment under sudo.

Fedora has an approximately [13-month release lifecycle](https://docs.fedoraproject.org/en-US/releases/lifecycle/).
Re-evaluate and update the pinned image before Fedora 43 reaches end of life;
the version pin does not extend distro security support.

## Starting and provisioning

```bash
vagrant up
vagrant ssh
cd /vagrant
```

The first start downloads/imports the pinned box and provisions dependencies.
Later `vagrant up` commands boot the existing environment without provisioning.
Use `vagrant provision` after changing provisioning, or `vagrant up --provision`
when deliberately booting and reprovisioning together. Neither command switches
an existing VM to a different base image.

Do not destroy an existing VM blindly: its guest-local run artifacts and agent
memory are not on the shared mount. Export finalized runs and preserve any
needed private offline database snapshots before replacing a VM. Existing VMs
and saved data are never automatically migrated or deleted.

## Networking tools

Alongside Mininet, `mnexec`, Open vSwitch and its test controller, the VM bundles:

| Commands | Purpose |
| --- | --- |
| `iperf`, `iperf3` | Throughput testing; the maintained example still uses iperf v2 |
| `tcpdump` | Packet capture |
| `traceroute`, `mtr` | Path and reachability diagnosis |
| `ethtool` | Link and device inspection |
| `dig` | DNS queries |
| `ip`, `ss`, `tc` | Interfaces, routes, sockets, and traffic control |
| `ping`, `nc` | Connectivity and TCP/UDP probing |

Tools being installed does not authorize agents to execute them. Agent access
still requires explicitly configured capabilities. Captures may contain
sensitive traffic; store and share them accordingly.

## Verification

Run `scripts/test-vm.sh` from the host, only against the disposable VM. It checks
the bundled commands as well as Python imports, tests, lint, types, OVS, live
networking and cleanup. Missing diagnostic commands fail verification but do not
prevent independent live-network checks. Missing native networking prerequisites
skip destructive live checks.

The storage acceptance check is separate. Inside the VM:

```bash
cd /vagrant
sudo scripts/vm-run.sh python scripts/check-vm-storage.py
```

Retain the printed `BUNDLE` path, halt and boot the VM from the host, then verify
the same bundle inside the guest:

```bash
sudo scripts/vm-run.sh python scripts/check-vm-storage.py verify BUNDLE
```

## Base image selection

`bento/fedora-43` was chosen over Ubuntu, Debian, and openSUSE in a 2026-10-06
startup, footprint, and compatibility evaluation (24.33 s median repeat start,
2.39 GiB initial root usage, 0.89 GiB compressed box download). See git history
for the full benchmark measurements.
