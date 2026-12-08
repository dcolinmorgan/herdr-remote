.PHONY: relay-run relay-plugin ios-build test

relay-run:
	uv run relay/herdr_relay.py

relay-plugin:
	herdr plugin link .

ios-build:
	cd herdi-ios && swift build

test:
	sh tests/run.sh
