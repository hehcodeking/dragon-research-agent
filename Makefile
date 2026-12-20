.PHONY: demo test architecture serve clean

demo:
	./run.command demo

test:
	@python="$${DRAGON_PYTHON:-}"; \
	if [ -z "$$python" ] && [ -x "$$HOME/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3" ]; then \
	  python="$$HOME/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/bin/python3"; \
	fi; \
	if [ -z "$$python" ]; then python=python3; fi; \
	"$$python" -m unittest discover -s tests -v

architecture:
	./run.command agent-architecture

serve:
	./run.command serve --directory reports --port 8765

clean:
	rm -rf reports state build dist *.egg-info dragon_agent.egg-info
