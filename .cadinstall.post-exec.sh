# Post-exec commands for a cadinstall release (see lib/post_exec.py).
# The install copy strips setuid, so the helper is made setuid cadtools here.
# chown clears the setuid bit, so it has to come before chmod.
sudo /usr/bin/chown cadtools:vendor_tools ./bin/.sudo
sudo /usr/bin/chmod 4755 ./bin/.sudo
