# Animus peer installer

Extract the entire ZIP on the intended peer. It requires 64-bit CPython 3.11–3.14 with virtual environment support.
The Hub's default bundles cover Windows and Linux x86-64 and macOS on Apple Silicon.

- Windows: run `install.bat` or run `install.ps1` in PowerShell.
- Linux or macOS: run `bash install.sh`.

The installer authenticates with the configured Hub and checks the download's
SHA-256 before changing the peer. The Hub supplies the Animus wheel and its
dependencies. The peer installs them from the local bundle.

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
