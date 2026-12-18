# SantaWork iOS

Native SwiftUI companion app that opens a SantaWork dashboard in a `WKWebView`.

- Add one or more servers (LAN or Tailscale `http://`/`https://` URL, optional access token) under **Manage Servers**.
- Switch between machines in a SantaWork Mesh (`/api/mesh/nodes`, proxied via `/mesh-node/<id>/`).
- Page zoom and text size controls, remembered across launches.

Requires iOS 17+. Bundle id: `io.santawork.ios`.

## Build

```sh
xcodebuild -project apps/ios/SantaWorkiOS/SantaWorkiOS.xcodeproj -scheme SantaWorkiOS \
  -sdk iphonesimulator -configuration Debug CODE_SIGNING_ALLOWED=NO build
```

Or open `SantaWorkiOS.xcodeproj` in Xcode, pick your team under Signing, and run.

## Tests

```sh
cd apps/ios/SantaWorkiOS
swiftc -o /tmp/sw-ios-test tests/EndpointAndLayoutTests.swift \
  SantaWorkiOS/ServerEndpoint.swift SantaWorkiOS/PageZoom.swift SantaWorkiOS/TextScale.swift
/tmp/sw-ios-test
```
