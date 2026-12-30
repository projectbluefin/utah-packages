---
name: gnome-shell-theme-patches
description: >-
  Carry and verify GNOME Shell theme fixes in the package recipe.
metadata:
  type: procedure
---

# GNOME Shell theme patches

For a theme regression, check the Sass in the release locked by
`config/upstream-sources.json`. Carry the fix beside the other patches in
`packages/gnome-shell/` and register it with `Patch:` in the spec;
`%autosetup -S git` applies the registered patches. Preserve the imported
provenance in `.hummingbird-upstream.json`.

Nested Sass direction selectors need `&:ltr` and `&:rtl` when the rule must
style the parent widget itself. Bare `:ltr` and `:rtl` target descendants.
For the password entry, this distinction determines whether its content
reserves space for the submit button and avoids overlapping the reveal icon
([issue #289](https://github.com/projectbluefin/utah-packages/issues/289)).

Verify patches apply to the locked source and inspect both direction rules.
Package builds belong in the pinned GitHub Actions environment described in
the [contribution guide](../contributing.md#execution-environment). Visual
acceptance needs the rebuilt package in a GNOME session: check both the lock
screen and initial login, in left-to-right and right-to-left layouts, with the
password entry focused and the reveal and submit controls visible. Source
checks alone do not establish that the controls render without overlap.

## JavaScript behaviour patches

The same recipe carries fixes to GNOME Shell's JavaScript, such as
`gnome-shell-startup-wait-for-extensions.patch` (the session opened in the
Activities overview because the startup animation ran before dash-to-dock was
enabled, GNOME issue 8917). Generate the patch with `git format-patch` against
the release tag the lock names, so `%autosetup -S git` applies it.

You can test a JavaScript patch in a running image without rebuilding the
package. The Shell's JavaScript is compiled into a GResource, and GLib lets you
overlay single files. Put the patched files in the VM and set, for example,
`G_RESOURCE_OVERLAYS=/org/gnome/shell/ui/layout.js=/var/tmp/overlay/ui/layout.js`
in `/etc/environment.d/`. Then end the user's session with
`loginctl terminate-user <user>`, so the next login starts a new user manager
that reads the variable. The journal of that session shows `Opened file ...
as a resource overlay`. The overlaid files must come from the same Shell
release as the image.

## GJS patches

A Shell freeze or crash whose stack ends in `ObjectInstance` or `ToggleQueue`
is in GJS, not in the Shell's JavaScript, so its patch belongs in
`packages/gjs/`. Put the regression test in the same patch, in
`test/gjs-test-toggle-queue.cpp` or its neighbours: the recipe's `%check` runs
GJS's C test suite, so building the package runs it. Meson exits 0 when
`--suite` matches nothing, so take the suite name from GJS's `test/meson.build`.
Make a deadlock test wait for a bounded time and then fail, because a test that
hangs only shows up as a build timeout.

`gjs-toggle-queue-gsettings-deadlock.patch`
([issue #1706](https://github.com/projectbluefin/utah-packages/issues/1706))
follows one rule to keep when rebasing it: GObject references are dropped only
after the toggle queue is unlocked, because dispose code can wait for another
thread that needs the queue.
