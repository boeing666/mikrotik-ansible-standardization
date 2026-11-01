# Ansible для плейбуков стандартизации: модули community.routeros работают через API RouterOS (порт 8728)
FROM python:3.13-alpine
RUN pip install --no-cache-dir ansible-core==2.18.6 librouteros==3.4.1 \
 && ansible-galaxy collection install community.routeros:==3.8.0 -p /usr/share/ansible/collections
WORKDIR /ansible
ENV ANSIBLE_CONFIG=/ansible/ansible.cfg PYTHONUNBUFFERED=1
