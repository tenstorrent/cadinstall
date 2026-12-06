# cadinstall
EDA CAD tool installation and management utility

This utility facilitates the deployment of EDA CAD tools by copying a staged tool installation (owned by a user account) to the central tool installation area (owned by a faceless account). It achieves this by running commands via a protected setuid binary.

## Features
- Automates the deployment of EDA CAD tools.
- Ensures proper permissions and ownership during installation.
- Supports copying as a protected faceless account via setuid
- Alternative listener daemon mode for environments where setuid is not available (e.g., containers)

## Installation
1. Clone this repository:
   ```bash
   git clone https://github.com/tenstorrent/cadinstall
   ```
2. Navigate to the project directory:
   ```bash
   cd cadinstall
   ```
3. Follow the setup instructions in the documentation.

## Usage
Run the utility with the --help switch for full usage explanation and global switches to control stdout verbosity and dryrun mode:
```bash
python cadinstall.py --help
```
There is currently only one subcommand supported - install. Run the subcommand with the --help switch for full usage explanation:
```bash
python cadinstall.py install --help
```

## Modulefiles

`install` gives the version it publishes a modulefile:

- `--modulefile PATH` installs PATH as `<version>` for this release and leaves
  the tool's template untouched. Later installations of the same tool inherit
  it, so a version can carry its own environment without replacing the default
  everyone else uses.
- Without `--modulefile` the version modulefile is a hard link to the modulefile
  of the most recently installed version of the tool. A tool that has no other
  version yet links to its template, preferring `.commonModuleFile` over
  `commonModuleFile`, and a tool with no template at all gets a generated
  `.commonModuleFile`.

Hard links mean deleting one version's modulefile cannot change or break another
version's. A first install of a brand-new tool also creates the vendor/tool and
modulefile directories with the release mode (`2755`) and ownership, so no
privileged bootstrap step is needed.

## Deleting a release

`delete` removes the version directory and its modulefile, and refuses to leave a
broken symlink behind: if `latest`, `stable`, `current` or any other symlink in
the tool directory still points at the version, it names the links and asks for
them to be re-pointed with `addlink` first. Pass `--remove-links` to delete them
with the version; deleting the last installed version always removes them.
`--yes` skips the interactive `DELETE` confirmation for automated use.

## Deploying the setuid helper

`src/sudo.c` is the setuid binary that runs a command as its owner. It reads the
command allow list from `<release>/etc/allowed_commands`, resolving it from
`/proc/self/exe`, so the list always belongs to the release the binary was
installed from (with `/tools_vendor/FOSS/cadinstall/latest/etc/allowed_commands`
as the fallback).

The list decides what this binary may run as its owner, so it is opened with
`O_NOFOLLOW | O_NONBLOCK` and then checked with `fstat` on the descriptor that
is read. The file must be a regular file, not a symlink or a fifo, owned by the
account the binary runs as or by root, and not writable by group or other.
Anything else is refused and the command does not run; a missing or untrusted
list fails closed rather than falling back to "allow".

```bash
gcc -o ../bin/.sudo sudo.c
sudo chown cadtools:vendor_tools ../bin/.sudo
sudo chmod 755 ../bin/.sudo
sudo chmod u+s ../bin/.sudo
```

## Staged files

An install stages small files (`.cadinstall.metadata`, a generated modulefile
template) in `TMPDIR` and copies them to the publish host as the install
account. The staging copies are created owner-only (`0700`/`0600`) and handed to
the install account, so no group or other permission is needed while the file
exists locally. The installed copy carries the permissions it actually needs:
`0644` for a modulefile, which every user that loads it must be able to read.

## Publishing metadata

`attach` copies post-install metadata files (`metadata.json`, `install.log.zst`,
`manifest.jsonl.zst`, `signature.json`) into `<release>/.ttconjurer/`. It never
changes anything else in the release.

## No-Setuid Mode (Listener Daemon)

For environments where setuid functionality is disabled or unavailable (such as inside containers), cadinstall supports a listener daemon mode. The listener runs as a privileged user and executes commands on behalf of cadinstall.

See [LISTENER_SETUP.md](LISTENER_SETUP.md) for detailed setup instructions and [NO_SETUID.md](NO_SETUID.md) for the design document.

Quick start:
```bash
# 1. Create configuration file (if not exists)
cp config/cadinstall.json.example config/cadinstall.json

# 2. Edit config and set "enabled": true in the listener section

# 3. Start the listener daemon
sudo bin/cadinstall_listener_ctl.sh start

# 4. Use cadinstall normally - it will automatically use the listener
python cadinstall.py install --vendor synopsys --tool vcs --version 2023.12 --src /tmp/vcs_install
```

## Contributing
We welcome contributions! To contribute:
1. Fork the repository.
2. Create a new branch for your feature or bugfix:
   ```bash
   git checkout -b feature-name
   ```
3. Commit your changes and push the branch:
   ```bash
   git commit -m "Description of changes"
   git push origin feature-name
   ```
4. Open a pull request.

## License
This project is licensed under the Apache License 2.0. See the [LICENSE](LICENSE) file for details.
