# Dedicated Problems archive volume

Keep the existing data volume mounted at /data. The DB, extracted statement
assets, imports, exports and temporary workspaces use this volume. Only
/data/packages is mounted from zoj-problems-archives, a local driver ext4
volume on a dedicated persistent block device. Use a stable device identifier
and rw,noatime,nosuid,nodev,noexec. Mount with volume-nocopy.

Before activation, put the filesystem UUID in .zoj-archive-uuid on the
archive volume, owned by the service user. Give that user write access to
the volume. Copy all content-addressed ZIPs (including past revisions) and
verify SHA-256 against the basename on both devices. Keep the SSD originals
until after cutover. Place the UUID in archive-uuid in the blue/green
controller state directory and use a new backend release with this controller.
After activating, put the same .zoj-archive-uuid marker on the data volume
to protect standalone imports. Mount both volumes for offline tools and
back up both volumes. The marker prevents an SSD-only client writing to
a hidden directory when the archive device is missing.

Compare the complete inventory again after cutover. Confirm the API and
worker use the same volume. The previous release is eligible for rollback
only if it has the same archive UUID. Keep two tested releases using the
new mount before retiring the pre-migration copy. If the disk is unavailable,
restore the original device or a verified backup before starting the services.
