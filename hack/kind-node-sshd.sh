# Runs in a kind node container (sh -s). Installs sshd for root. Also installs the network tools
# that real nodes have and that the kind image does not have (ping, tcpdump).
set -e
if ! command -v sshd > /dev/null || ! command -v ping > /dev/null || ! command -v tcpdump > /dev/null; then
  apt-get update -qq > /dev/null
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq openssh-server iputils-ping tcpdump > /dev/null
fi
mkdir -p /root/.ssh /run/sshd
chmod 700 /root/.ssh
touch /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys
if ! systemctl start ssh 2> /dev/null; then
  /usr/sbin/sshd
fi
