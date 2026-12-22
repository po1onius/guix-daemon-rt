GUIX_BUILD ?= guix build
PYTHON ?= python3
REFERENCE ?= guix-daemon
MIB ?= 64

.PHONY: all check check-interop check-linux check-offload check-system benchmark

all:
	$(GUIX_BUILD) -f guix.scm

check: test = tests.py
check-linux: test = linux-tests.py
check-offload: test = offload.py
check check-linux check-offload:
	@set -eu; out="$$($(GUIX_BUILD) -f guix.scm)"; \
	$(PYTHON) -B $(test) "$$out/bin/guix-daemon"

check-interop: test = interop.py
benchmark: test = benchmark.py
benchmark: size = $(MIB)
check-interop benchmark:
	@set -eu; out="$$($(GUIX_BUILD) -f guix.scm)"; \
	reference="$$(command -v "$(REFERENCE)")" || { echo "请用 REFERENCE 指定 C++ 版 guix-daemon" >&2; exit 1; }; \
	if test "$$reference" -ef "$$out/bin/guix-daemon"; then echo "请选用独立的 C++ 对照程序" >&2; exit 1; fi; \
	$(PYTHON) -B $(test) "$$out/bin/guix-daemon" "$$reference" $(size)

check-system:
	$(GUIX_BUILD) --keep-going --max-jobs=2 -f system-tests.scm
