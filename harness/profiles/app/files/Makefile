# Managed by harness (app profile). Each target skips platform dirs that don't exist.
# Defaults: scheme = name of ios/*.xcodeproj, destination = first available iPhone simulator.
IOS_SCHEME ?= $(basename $(notdir $(firstword $(wildcard ios/*.xcodeproj))))
IOS_DEST ?= platform=iOS Simulator,name=$(shell xcrun simctl list devices available 2>/dev/null | grep -m1 iPhone | sed -E 's/^ +//; s/ \([0-9A-F-]+\).*//')

.PHONY: setup dev test build check

setup:
	@if [ -f web/package.json ]; then (cd web && npm ci); fi
	@if [ -f ios/Podfile ]; then (cd ios && pod install); fi
	@if [ -d android ]; then (cd android && ./gradlew -q help >/dev/null); fi

dev:
	@if [ -f web/package.json ]; then cd web && npm run dev; else echo "dev: open ios/ in Xcode or android/ in Android Studio"; fi

test:
	@found=0; \
	if [ -f web/package.json ]; then found=1; (cd web && npm test --silent) || exit 1; fi; \
	if [ -d android ]; then found=1; (cd android && ./gradlew -q testDebugUnitTest) || exit 1; fi; \
	if [ -d ios ]; then found=1; (cd ios && xcodebuild test -quiet -scheme "$(IOS_SCHEME)" -destination "$(IOS_DEST)") || exit 1; fi; \
	if [ $$found = 0 ]; then \
	  echo "WHAT: no ios/, android/ or web/ directory"; \
	  echo "WHY:  the app profile tests whichever platforms exist, and none do yet"; \
	  echo "FIX:  scaffold one (e.g. npx create-vite web, or create the Xcode/Android project)"; exit 1; fi

build:
	@if [ -f web/package.json ]; then (cd web && npm run build --if-present) || exit 1; fi
	@if [ -d android ]; then (cd android && ./gradlew -q assembleDebug) || exit 1; fi

check: test build
