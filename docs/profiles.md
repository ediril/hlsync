# Profiles and mapping

[← HLSync README](../README.md)

A profile identifies one deployment target: protocol, host, port, remote root,
credential environment-variable names, and one local root. Multiple
profiles may use the same server. Credential values are never stored in
`~/.hlsync/configs.json`.

FTPS is the default protocol; SFTP is also supported (see
[SFTP profiles](#sftp-profiles)). Override credential variable names when
creating a profile if needed:

```console
hlsync create staging \
  --host ftp.example.com \
  --remote-root /public_html/staging \
  --local-root /path/to/project \
  --username-env STAGING_FTPS_USERNAME \
  --password-env STAGING_FTPS_PASSWORD
```

`--host` defaults to the `PROD_FTPS_HOST` environment variable
(`PROD_SFTP_HOST` for SFTP profiles), and `-r` is short for `--remote-root`.
The remote root defaults to the profile name, relative to the login folder, so
with the host set in your shell a profile needs only a name:

```console
export PROD_FTPS_HOST=ftp.example.com
hlsync create staging                        # remote root: staging
hlsync create staging -r /public_html/staging
```

`create` copies the host into the profile and names it in its output, so later
changes to the variable do not affect existing profiles.

The remote root is either absolute (`/public_html/site`) or relative to the
folder the account logs in to (`site`). A relative root is resolved each time
HLSync connects, and messages show the resolved path, such as `Remote root
/home/deploy/site does not exist yet`. `.` deploys into the login folder
itself; avoid it when that folder is the account's home, because `push -p`
deletes remote files that are not in the local folder, including
`.ssh/authorized_keys`. Give each site its own folder instead.

HLSync stores the canonical absolute local root and maps every descendant to
the same relative path under the remote root. Roots may not overlap across
profiles. Remapping requires confirmation and defaults to no.

The remote root does not need to exist yet. `connect` and `diff` report
`Remote root /public_html/staging does not exist yet; push will create it.` and
treat the remote as empty, so check that path for typos.
`push` then creates every missing folder of the root, such as both `staging/`
and a missing parent, before uploading. A root path that exists but cannot be
entered, such as a file or a folder without permission, still fails to connect.

Use `update` to change a profile after creation. It takes the same options as
`create`, changes only the settings you give, shows the change, and asks for
confirmation. Rules are kept:

```console
hlsync update staging --local-root .            # map the current directory
hlsync update staging -r /new/remote/root
hlsync update staging --protocol sftp
```

Changing the protocol also moves each setting that is still on the old
protocol's default to the new protocol's default: the port (21 to 22), the
credential variables (`PROD_FTPS_*` to `PROD_SFTP_*`), and the host when it
matches the old protocol's host variable and the new one is set. Settings you
chose yourself stay, so give `--port` or `--username-env` again if they change
too.

The normal workflow is to run HLSync inside a mapped root or one of its
descendants. The current directory selects the containing profile and relative
local scope automatically:

```console
hlsync profiles          # all profiles; * marks the current one
hlsync profile           # current profile name
hlsync profile --details # current profile details
hlsync profile staging   # verify and print a named profile
hlsync profile staging --details
hlsync root staging      # print the mapped local root only
hlsync cd staging        # change to it (after a one-time hlsync setup)
hlsync connect            # verify FTPS, then disconnect
hlsync remove staging    # remove local configuration only
```

Outside every mapped root, `hlsync profile` reports that no profile is active
and suggests `hlsync PROFILE COMMAND`. Commands that require a profile need
that explicit profile prefix. Named and inferred lookups both require
`--details` for the full view.

To switch to a profile's folder and enable tab completion, run `hlsync setup`
once. It adds a small `hlsync` shell function and completion handler to
`~/.zshrc` or `~/.bashrc`, chosen from `$SHELL`. Open a new terminal (or source
the startup file), and then:

```console
hlsync cd staging   # change to the staging profile's local root
hlsync cd           # back to the current profile's root from a subfolder
```

Tab completes commands, profile names (both after `cd`/`profile`/`update`/etc.
and as a leading `PROFILE COMMAND` prefix), options and option choices such as
`--protocol`, and local paths. With a leading profile prefix such as
`hlsync staging push <Tab>`, Tab completes paths inside that profile's local
root even from outside it. Completion stays local and never connects to a
remote server. In zsh, `hlsync setup` also aliases `hlsync` with `noglob` so
wildcards such as `*.php` reach `hlsync` directly without quotes, and
completion requires zsh's completion system (`compinit`, already enabled by Oh
My Zsh and most zsh configurations).

A program cannot change its shell's directory, so `cd` needs that function;
without it, `hlsync cd` explains how to run `setup`. The function only handles
`hlsync cd`; flags like `hlsync cd --help` and every other command run `hlsync`
unchanged. Running `setup` again updates the block in place, and a symlinked
startup file stays a symlink. Without setup, `root` prints only the path, so
`cd "$(hlsync root staging)"` also works.

An unqualified profile-aware command fails outside every mapped root. When you
intentionally need to operate from elsewhere—or override the profile inferred
from the current directory—put the profile before the command. The override
lasts for that command only and uses the selected profile's local root as its
working directory:

```console
hlsync staging list
hlsync staging diff templates
hlsync staging push templates -r
```

No profile selection is persisted between commands.

## SFTP profiles

Create an SFTP profile with `--protocol sftp`. The port defaults to 22:

```console
export PROD_SFTP_USERNAME=deploy
hlsync create blog --protocol sftp --host vm.example.com -r blog
```

To switch an existing FTPS profile, run `hlsync update PROFILE --protocol sftp`.
To prepare a server, see [Setting up a server for SFTP](sftp-server.md).

SFTP logs in the way `ssh` does. HLSync offers, in order, the keys in your
ssh-agent, any `IdentityFile` that `~/.ssh/config` lists for the host, and your
default keys in `~/.ssh` (such as `id_ed25519`). The username comes from the
profile's username variable. A password is optional: when the profile's
password variable is set, HLSync also offers it.

Each protocol has its own default variables, so an FTPS password is never
offered to an SSH server:

| Protocol | Host            | Username             | Password             | Port |
| -------- | --------------- | -------------------- | -------------------- | ---- |
| FTPS     | `PROD_FTPS_HOST` | `PROD_FTPS_USERNAME` | `PROD_FTPS_PASSWORD` | 21   |
| SFTP     | `PROD_SFTP_HOST` | `PROD_SFTP_USERNAME` | `PROD_SFTP_PASSWORD` | 22   |

With key login, an SFTP profile usually needs only `PROD_SFTP_USERNAME`.
`PROD_SFTP_PASSWORD` is the server account's login password, not a key
passphrase; never put a passphrase in it.

HLSync cannot ask for a key passphrase. A key with a passphrase must be in
ssh-agent. On macOS, `ssh-add --apple-use-keychain ~/.ssh/KEY` adds it once and
stores the passphrase in the keychain. After a restart, run
`ssh-add --apple-load-keychain`, or `ssh` to the server once, before `hlsync`.
Other `~/.ssh/config` settings, such as `HostName`, `Port`, and `User`, are not
applied; the profile records those itself.

HLSync verifies the server against `~/.ssh/known_hosts` and refuses hosts that
are missing from it or whose key changed. Before the first connection, run
`ssh` once (for example `ssh deploy@vm.example.com`) to check and save the host
key, then `hlsync connect`.

An absolute remote root is a path on the server's file system, such as
`/var/www/site`, unless the server confines the account to a chroot. A relative
root starts at the account's home folder, so with a deploy account whose home
is `/srv/sites`, `-r blog` deploys to `/srv/sites/blog`, and the first push
creates it. Everything else works as with FTPS: staged and verified uploads, `-j` parallel uploads
(each one a separate SSH connection), pruning, pull, and creation of a missing
remote root. SFTP returns every file's size and modification time in one
listing request, so large folders list quickly.

