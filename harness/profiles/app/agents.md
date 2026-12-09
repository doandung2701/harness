## App profile

Layout: each platform has its own directory. Make targets skip the ones that are missing.

| dir        | stack                     | test                                        |
|------------|---------------------------|---------------------------------------------|
| `ios/`     | Swift / SwiftUI, Xcode    | `xcodebuild test` (scheme `IOS_SCHEME`)     |
| `android/` | Kotlin, Gradle            | `./gradlew testDebugUnitTest`               |
| `web/`     | npm project               | `npm test`                                  |

Override the iOS target in the Makefile: `make test IOS_SCHEME=MyApp IOS_DEST='platform=iOS Simulator,name=iPhone 16'`.

Rules:
- Features are user-visible behaviors ("User can export a quote card as PNG"), each with a test that proves it.
- Keep shared product rules (copy, pricing, limits) in one place per platform. Don't duplicate magic values.
- Never commit signing material (`*.jks`, `keystore.properties`, provisioning profiles).
- Store assets and submission docs go in `store-assets/` and `docs/`. They are not code, so the gate doesn't check them.
