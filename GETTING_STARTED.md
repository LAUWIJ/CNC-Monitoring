# Getting started with Git (for a new site / colleague)

The step-by-step installation is in **[docs/SETUP.md](docs/SETUP.md)**. This page adds what's different when
you work with Git, for example to share fixes between two sites.

Everything that is specific to one site - machines, IP addresses, passwords, the database, the FANUC Windows
libraries - is **not** in the repository. You create your own copy of those, and they stay on your own PC.

Working with an AI assistant? Point it to **AGENTS.md** (install, checks, safety rules); for code changes
also **AI_HANDOVER.md**.

## Get the code

1. Install **GitHub Desktop** (https://desktop.github.com) and sign in.
2. *File > Clone repository* -> choose this repository and a local folder, e.g. `C:\CNC-Monitoring`.
3. Continue with [docs/SETUP.md, step 3](docs/SETUP.md#3-install-on-a-windows-pc) (`install.bat`).

## Updates and your own changes

- **Get updates**: GitHub Desktop -> *Fetch origin* -> *Pull*. Your `config.toml`, `data\` and `FOCAS\`
  are never touched by this. Then run `install.bat` and restart the monitor (or `deploy.bat` for the Pi).
- **Changing something yourself** (a fix, a new feature): make a *branch* in GitHub Desktop, commit, and
  open a *pull request*. Then the changes can be reviewed and shared with the other site.
- Keep site-specific things out of shared files: machines go in `config.toml`, your Pi in
  `pi\pi_settings.local.bat`.
