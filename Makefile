PREFIX ?= /usr
SBINDIR ?= $(PREFIX)/sbin
LIBDIR ?= $(PREFIX)/lib/kvm-guest-reboot
UNITDIR ?= $(PREFIX)/lib/systemd/system
COMPLETIONDIR ?= $(PREFIX)/share/bash-completion/completions
SYSCONFDIR ?= /etc
DESTDIR ?=

all:

install:
	install -D -m 755 kvm-guest-reboot $(DESTDIR)$(SBINDIR)/kvm-guest-reboot
	install -D -m 644 guest-detect.sh $(DESTDIR)$(LIBDIR)/guest-detect.sh
	install -D -m 644 systemd/kvm-guest-reboot.service $(DESTDIR)$(UNITDIR)/kvm-guest-reboot.service
	install -D -m 644 systemd/kvm-guest-reboot.timer $(DESTDIR)$(UNITDIR)/kvm-guest-reboot.timer
	install -D -m 644 kvm-guest-reboot.conf $(DESTDIR)$(SYSCONFDIR)/kvm-guest-reboot.conf
	install -d -m 755 $(DESTDIR)$(SYSCONFDIR)/kvm-guest-reboot/hooks.d
	install -D -m 644 completions/kvm-guest-reboot $(DESTDIR)$(COMPLETIONDIR)/kvm-guest-reboot

check test:
	PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v

.PHONY: all install check test
