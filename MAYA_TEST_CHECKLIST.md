# Before the first public preview

Use disposable test scenes and an independent backup, never your only project copy.

- [ ] On Mac create a small Maya project on an external drive: one nested reference, one texture (optionally UDIM), one nonempty exported Alembic cache. Save with absolute paths; record original paths.
- [ ] Connect the same disk to Windows; verify files are readable and writable. Enter the former `/Volumes/.../Project` root and current drive-letter project root. Confirm all three previews, including an intentionally missing file that must not be rewritten.
- [ ] Repair each supported category; verify backup contents, unchanged missing paths, and no remaining ready mappings. Open the shot with refs OFF, inspect, repath, load one and load all. Check textures, scrub caches and save as a new version.
- [ ] Return to Mac and repeat with reversed mapping. Test a different Windows drive letter if available.
- [ ] Verify UI layout and report export on both operating systems. Test cancel, incorrect root, missing assets, referenced/locked attributes, and backup restoration.
- [ ] Confirm `.mb` files are not edited on disk and supported live operations do not automatically save.
- [ ] Review ownership, third-party code provenance, chosen license and release notes before making the repository public.

Record Maya version, OS version, drive filesystem and observed results. Only claim tested support after completing these checks.
