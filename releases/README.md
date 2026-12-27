# Release notes

Merging a new `vX.Y.Z.md` here to `main` publishes that version: `release.yml`
runs the tests, creates the GitHub release with the file as its notes, and
starts the image build. Editing an existing file does nothing, and neither does
anything in a PR before it merges.

One new file per merge, and the version has to be higher than the last one.
Say how the release affects the Home Assistant add-on (see `AGENTS.md`).
