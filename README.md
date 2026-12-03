# anikodev SMP pack

Packwiz modpack for mc.anikodev.org (Minecraft 26.3, Fabric 0.20.1). Served at https://smp.anikodev.org/pack.toml. Friends import `anikodev-SMP.zip` into Prism once, and Prism runs packwiz-installer before every launch to pull changes.

## Changing the pack

```sh
packwiz modrinth add <slug or url>   # add a mod
packwiz update --all                 # update every mod
packwiz remove <name>                # remove a mod
packwiz refresh                      # always run before deploying
```

Then deploy the folder. Friends get the change on their next launch.

A Minecraft or Fabric Loader version change also needs a new instance zip, or each friend has to change the version in Prism under Edit → Version.

`mods/busybodies-fabric-26.3-0.2.1.jar` is a file, not metadata, because Busy Bodies is only on CurseForge. `servers.dat` has `preserve = true`, so it is written once and friends' own server lists are kept.

Cloudflare caches `.zip` files for up to 4 hours and this token can't purge them, so a changed instance zip needs a new filename. Update the link on the guide page to match. `.toml` files aren't cached, so mod updates reach friends right away.
