# ISG packages

A `.deb` of the iconik Storage Gateway put here is installed into the image instead of the one of
the apt repository: a build that is not published yet, for example. The image takes the latest one
of its Ubuntu release and architecture, e.g. `iconik-storage-gateway_4.2.0-1noble_amd64.deb` for
an `ubuntu:noble` image on x86_64. Other files are ignored.

Remove the `.deb` and build again to use the apt repository.
