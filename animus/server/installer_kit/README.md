# Animus peer installer

Extract the entire ZIP on the intended peer. Keep the installer and
`peer.env` in the same folder.
The Hub's default bundles cover Windows and Linux x86-64 and macOS on Apple Silicon.

- Windows x64: run `AnimusPeerSetup.exe` if it is included. It includes Python
  and the Animus dependencies, and automatically reads `peer.env`.
- Windows ZIP without the EXE: run `install.bat` with 64-bit CPython 3.11–3.14.
- Linux or macOS: run `bash install.sh` with 64-bit CPython 3.11–3.14.

The installer authenticates with the configured Hub and verifies the package
before changing the peer. The EXE installs its own embedded package. The shell
installers download their packages from the Hub.

If the Hub is configured with Microsoft Entra ID, approve the installation in
the browser using an authorized account. On a headless peer, open the printed
approval link on another device. The approval applies to that Node ID and expires
after ten minutes.

Use a newly downloaded kit for the **same Node ID** to update a peer or replace
its local key with the key currently provisioned by the Hub. Local memories
stay in their existing data directory.

The panel also offers PowerShell and curl commands. Those use the same Hub
download and prompt for the peer key.

Treat the ZIP and `peer.env` like passwords. Transfer them privately to the
intended peer and remove any spare copies after installation.
