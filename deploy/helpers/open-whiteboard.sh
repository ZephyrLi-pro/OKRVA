#!/bin/sh
set -eu
systemctl --user start okrva-whiteboard.service
exec gdbus call --session --dest org.okrva.Whiteboard --object-path /org/okrva/Whiteboard --method org.okrva.Whiteboard.Raise
