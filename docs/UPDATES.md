# LYRA updates (OTA)

LYRA installs **signed** releases. It switches to a new release in one atomic step,
health-checks it, and rolls back by itself when something fails. Interface details are in
`docs/V04_CONTRACTS.md` ("lyra-update"); the code is in `pi/lyra/update/`.

```
/opt/lyra/releases/<version>/   one read-only tree per release (lyra/ os/ scripts/ installation/ MANIFEST.json)
/opt/lyra/current  -> releases/<new>      every LYRA unit runs with PYTHONPATH=/opt/lyra/current
/opt/lyra/previous -> releases/<old>      rollback target (only the last 2 releases are kept)
/etc/lyra/update-keys/*.pub               trusted Ed25519 release keys
/var/lib/lyra-update/state.json           job phases, last result (survives power loss)
/run/lyra-update/status.json              progress for the touchscreen splash
```

## 1. Create the signing key (once)

Run this in WSL or Linux:

```
deployment/keygen.sh
git add pi/os/update/keys/lyra-release.pub && git commit -m "Release signing key"
```

* The private key goes to `~/.lyra/keys/lyra-release.key` (mode 600), or to `$LYRA_SIGNING_KEY`.
  The script will not overwrite an existing key, and it never writes a key inside the repo.
* **Back the private key up offline now**, for example in a password manager or on an encrypted
  stick. If you lose it, devices in the field will reject every future release, and you will have
  to reflash them.
* Devices trust the public key once a release (or image) that contains it is installed.

## 2. Make a release

1. Bump `VERSION` in `pi/lyra/config.py` and in `deployment/image-builder/VERSION`, then commit.
2. Optionally add these files and commit them:
   * `deployment/release/changelog/<version>.md` (otherwise the git log since the last tag is used)
   * `deployment/release/migrations/<version>.json` if the release changes data in
     `/var/lib/lyra`. Format: `[{"id": "...", "touches": ["playlists/x.json"]}]`. Those paths are
     backed up and restored on rollback. The database is always backed up.
   * New Debian packages go in `deployment/release/required-packages.txt`.
3. Run the release script:
   ```
   export LYRA_RELEASE_TOKEN=...        # = Worker secret RELEASE_ADMIN_TOKEN
   deployment/release.sh 0.4.1 [--channel beta] [--changelog FILE] [--requires-reboot]
   ```
   The script:
   * refuses to run on a dirty tree, on a version mismatch (it prints how to bump), or when the
     tag already exists;
   * runs the Pi tests and the emoji lint (`--skip-tests` skips them);
   * builds the bundle from `git archive HEAD`, so uncommitted files never ship;
   * signs it and verifies it again with the committed public key;
   * writes `dist/releases/lyra-<v>.tar.gz` and its `.sha256`;
   * uploads and publishes to `$LYRA_CLOUD_URL` (default `https://music.leyth.dev`);
   * creates the local tag `v<v>`.
4. Push the tag: `git push origin v<version>`.

`--no-upload` only builds the files, for an offline or USB release. To unpublish a release:
`DELETE /api/v1/admin/releases/<version>` with the same token.

## 3. Install on the device

The device never installs while music or a video is playing. It waits until playback stops,
unless "install now" is chosen.

| Where | How |
|---|---|
| Touchscreen | Settings > Updates > Check / Install / Roll back |
| Web (`http://lyra.local`) | Settings > Updates. You can also upload a `lyra-<v>.tar.gz` there (offline) |
| SSH | `sudo lyra update status`, `check`, `install [--now] [--reboot]`, `install FILE`, `rollback`, `config --auto on --channel beta` |
| USB stick | Put `lyra-<v>.tar.gz` in the top folder (or `lyra/`) of a FAT/exFAT/ext4 stick and plug it in. The update is verified and then **offered** in the UI. It is never installed automatically |

### What an install does

1. Downloads the bundle (resuming after a drop), or takes the uploaded file.
2. Checks the bundle:
   * the signature matches a trusted key, and every file's SHA-256 matches;
   * there are no extra or missing files, no links, devices or `..` paths;
   * the version is newer than the installed one;
   * `min_compatible_version <= installed`.
3. Unpacks to `releases/<v>.partial`, then renames it.
4. Installs any missing `required_packages`. This only works online; offline it fails here, and
   nothing has changed yet.
5. Backs up the database and any files the migrations touch.
6. Runs `install.sh --activate`, switches `current`, and restarts the LYRA services.
7. Health check, within 60 s:
   * `GET /api/status` returns 200;
   * `mpd` and `lyra-net` are active;
   * `lyra-screen` is active if `/dev/lyra-panel` exists.
8. Self-test of the **new** updater (`python3 -m lyra.update --self-test`). Then the install is
   committed and the updater restarts into the new code.

If any step after 5 fails, LYRA rolls back by itself:

* `current` goes back to the old release, and the old release is activated again;
* the database is restored;
* the services restart;
* `last_result` records `{ok:false, reason, rolled_back_to}`.

### Power loss

Each phase is written to `state.json` before it runs. At the next start, the updater either
finishes the job or undoes it:

* before the switch: the update is discarded;
* after the switch: the health check runs again, then the update is committed or rolled back;
* in all cases, partial downloads and unpacked trees are removed.

### If the new updater itself is broken

`lyra-update.service` has `OnFailure=lyra-update-rollback.service`. After 3 crashes in 10 minutes,
that unit runs `lyra.update.recover` with the **previous** release's code. It rolls back only if
an update job was in progress, or if the new release is still on probation (its updater has not
yet run for 3 minutes). It then starts lyra-update again.

### Manual rollback

Use "Roll back" (or `lyra update rollback`) to switch to `previous`. This runs through the same
health check. The pre-update database snapshot is restored only if the release you are leaving
declared migrations. Otherwise your newer library changes are kept.

## 4. Automatic updates and reboots

* **Off by default.** Turn it on with Settings > Updates > Automatic, or
  `lyra update config --auto on`. The setting is stored in `/var/lib/lyra-update/config.json`.
* When it is on, `lyra-update-check.timer` checks once a day, at a fixed random time per device.
  It installs only releases from the chosen channel (`stable` gets stable releases; `beta` gets
  beta and stable), and only when nothing is playing.
* A release with `requires_reboot` never reboots on its own. It reboots in one of two cases:
  * you chose "install and restart" (`install {reboot:true}`);
  * automatic updates are on, it is the quiet window (03:00 to 05:00 local time), and nothing is
    playing.

  Otherwise the status shows `requires_reboot: true`.

### OS security updates

* `unattended-upgrades` installs packages **only** from the Debian security archive
  (`pi/os/update/apt/`).
* The package lists refresh at about 03:30, and upgrades run at about 04:00, at low CPU/IO
  priority.
* `Automatic-Reboot "false"`: when a package asks for a reboot, `/run/reboot-required` appears.
  LYRA shows it as `os_reboot_required` (and `os_reboot_packages`), and you restart from the UI.
  With automatic updates on, the restart happens in the quiet window.

## 5. Key rotation

1. Create the new key: `deployment/keygen.sh --rotate`. This writes
   `~/.lyra/keys/lyra-release-next.key` and `pi/os/update/keys/lyra-release-next.pub`.
2. Commit, then publish a release signed with the **old** key that introduces the new one:
   `deployment/release.sh <v> --rotate-to pi/os/update/keys/lyra-release-next.pub`.
   Devices add the new key (`/etc/lyra/update-keys/rotated-<id>.pub`) after that release installs
   successfully.
3. Once your devices run that release, make the next key the current one:
   `mv ~/.lyra/keys/lyra-release-next.key ~/.lyra/keys/lyra-release.key`. Then remove the old
   `.pub` from `pi/os/update/keys/` in a later release.

## 6. Recovery when everything else fails

* `sudo lyra update status` shows the last result and its reason. For details:
  `journalctl -u lyra-update -u lyra-update-rollback`.
* Go back by hand, as root:
  ```
  cd /opt/lyra && ln -sfn releases/<old> current.tmp && mv -T current.tmp current
  bash /opt/lyra/current/installation/install.sh --activate --src /opt/lyra/current
  systemctl restart lyra-net lyra-core lyra-sync lyra-screen lyra-update
  ```
* Last resort: reflash the image. Music and settings in `/var/lib/lyra` survive only if you
  restore a backup (`lyra backup`).
