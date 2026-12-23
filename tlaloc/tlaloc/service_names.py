import re

_ALIASES = {"ldap": "adds", "http": "nginx", "https": "nginx",
            "apache": "nginx", "httpd": "nginx",
            "smtp": "postfix", "imap": "dovecot", "sql": "mysql",
            "mariadb": "mysql", "mysqld": "mysql",
            "ftp": "iisftp", "winrm": "enablewinrm"}


def service_key(name):
    key = re.sub(r"[^a-z0-9]", "", str(name).lower().removesuffix(".service"))
    return _ALIASES.get(key, key)


def scored_key(name):
    return service_key(str(name).rsplit("-", 1)[-1])
