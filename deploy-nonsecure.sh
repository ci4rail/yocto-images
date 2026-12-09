#!/bin/bash
TARGET=192.168.24.64
sudo scripts/make-gadget-image.sh cpu01-standard-image/install/images/moducop-cpu01/Standard-Image-Non-Secure-Boot-moducop-cpu01.mender_tezi.tar tezi.img
# The "Install Existing TEZI Image" helper mounts ~/tmp/tezi.img on the TC
scp tezi.img trooper@$TARGET:~/tmp/tezi.img
ssh -tt trooper@"$TARGET" 'cd ~/testfarm-helpers && robot-dev -t "Install Existing TEZI Image" helpers/'
# The installer leaves the DUT in recovery mode; power-cycle it to boot the new image
ssh -tt trooper@"$TARGET" 'cd ~/testfarm-helpers && robot-dev -t "DUT Power off" helpers/ && sleep 3 && robot-dev -t "DUT Power on" helpers/'
rm -f tezi.img || true
