.PHONY: i dev stop graph

# Thin wrappers around the mise tasks in mise.toml, which is where these are
# defined and documented (`mise tasks` lists them all).

i:
	mise run install

dev:
	mise run dev

stop:
	mise run stop

# GOLD_URL=sqlite:////path/to/gold.db points it at another gold than ./gold.db.
graph:
	GOLD_URL=$(GOLD_URL) mise run graph
