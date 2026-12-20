# Changelog

All notable changes to this project will be documented in this file.

This project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased](https://github.com/alexdlaird/amazon-auth/compare/1.1.5...HEAD)

## [1.1.5](https://github.com/alexdlaird/amazon-auth/compare/1.1.4...1.1.5) - 2026-12-20

### Fixed

- Amazon's "I am human" checkpoint page is now passed automatically and the request repeated, rather than the checkpoint being returned in place of the page asked for.

## [1.1.4](https://github.com/alexdlaird/amazon-auth/compare/1.1.3...1.1.4) - 2026-12-15

### Fixed

- An expired session that Amazon sends through sign-in on to another page, such as "Verifying browser capabilities", is now caught as needing sign-in.
- `PlaywrightJSAuthForm` signs in past Amazon's new "Verifying browser capabilities" page. Without it, sign-in reports a JavaScript challenge rather than an unknown page.

## [1.1.3](https://github.com/alexdlaird/amazon-auth/compare/1.1.2...1.1.3) - 2026-12-03

### Added

- `AmazonSession`'s `persist_cookies`, to keep cookies only in memory.

## [1.1.2](https://github.com/alexdlaird/amazon-auth/compare/1.1.1...1.1.2) - 2026-12-01

### Fixed

- Stability and bug fixes.

## [1.1.1](https://github.com/alexdlaird/amazon-auth/compare/1.1.0...1.1.1) - 2026-11-24

### Fixed

- Stability and bug fixes.

## [1.1.0](https://github.com/alexdlaird/amazon-auth/compare/1.0.0...1.1.0) - 2026-11-11

### Added

- Support for Python 3.14 and 3.15.

### Removed

- The `captcha` extra, which auto-solved the legacy image Captcha. A Captcha is still shown for its characters to be entered. To keep auto-solve, pin `amazon-auth[captcha]<1.1`, i.e. 1.0.

## [1.0.0](https://github.com/alexdlaird/amazon-auth/compare/0.3.0...1.0.0) - 2026-11-11

- First stable release of `amazon-auth`.

### Removed

- The deprecated `AmazonAuthConfig._default_data()` and `AuthConstants._apply_domain()`.

## [0.3.0](https://github.com/alexdlaird/amazon-auth/compare/0.2.6...0.3.0) - 2026-11-11

### Added

- `AmazonSession.import_cookies()`, to use the cookies of a browser signed in to Amazon.
- `PlaywrightBrowserLogin.launch_env()`, to launch the sign-in browser with its own environment.
- Multiple Amazon accounts, each with its own sessions, chosen with the `account` config key.

### Fixed

- Bug fixes and stability improvements.

## [0.2.6](https://github.com/alexdlaird/amazon-auth/compare/0.2.5...0.2.6) - 2026-11-10

### Deprecated

- `AmazonAuthConfig._default_data()`, renamed to `default_data()`.

## [0.2.5](https://github.com/alexdlaird/amazon-auth/compare/0.2.4...0.2.5) - 2026-11-10

### Deprecated

- `AuthConstants._apply_domain()`, renamed to `apply_domain()`.

### Fixed

- Bug fixes and stability improvements.

## [0.2.4](https://github.com/alexdlaird/amazon-auth/compare/0.2.3...0.2.4) - 2026-11-10

### Fixed

- Bug fixes and stability improvements.

## [0.2.3](https://github.com/alexdlaird/amazon-auth/compare/0.2.2...0.2.3) - 2026-11-09

### Fixed

- Bug fixes and stability improvements.

## [0.2.2](https://github.com/alexdlaird/amazon-auth/compare/0.2.1...0.2.2) - 2026-11-09

### Added

- [Building on `amazon-auth`](https://amazon-auth.readthedocs.io/downstream.html), for packages that extend its config, session, constants, selectors and CLI.

### Security

- `domain` must be an Amazon site over `https`, so credentials can't be sent to a mistyped or look-alike host.
- Redirects are never followed to `http://` or to re-send request data to another site, and drop `Origin` and `Referer` when they leave the site.
- Cookies from signing in with a browser keep `secure` and their expiry.
- The config file and `debug` output are only readable by the current user.

## [0.2.1](https://github.com/alexdlaird/amazon-auth/compare/0.2.0...0.2.1) - 2026-11-09

### Fixed

- `PlaywrightBrowserLogin.login()` no longer fails with `AttributeError` once sign-in completes in the browser, when used without `amazon-orders`. It verified the session against an `amazon-orders`-only URL.
- A config file whose `constants_class` or `selectors_class` names a package that isn't installed (for instance, one saved by `amazon-orders`, which shares the config file) falls back to the default class with a warning, instead of failing with `ModuleNotFoundError`.

## [0.2.0](https://github.com/alexdlaird/amazon-auth/compare/0.1.1...0.2.0) - 2026-11-09

### Removed

- The `amazon-auth` command and its `version` command. `amazon-auth` is a library to build on: a Click CLI built on it registers the `login`, `logout` and `check-session` commands from `amazonauth.cli`, as `amazon-orders` does.

## [0.1.1](https://github.com/alexdlaird/amazon-auth/compare/0.1.0...0.1.1) - 2026-11-09

### Security

- The `Host` header is no longer pinned, which sent Amazon's session cookies to any host requested, including through an off-site redirect.

## [0.1.0](https://github.com/alexdlaird/amazon-auth/compare/0.0.2...0.1.0) - 2026-11-05

### Added

- Sign-in, moved from `amazon-orders`, which now builds on it: `AmazonSession`, the sign-in forms, the WAF challenge solvers (`capsolver`, `anticaptcha` and `2captcha` extras), browser sign-in and challenge handling (`browser` extra), `AmazonAuthConfig`, `AuthConstants`, `AuthSelectors`, the `AmazonAuthError` exceptions, region data, and `select()` / `select_one()`.
- The `amazon-auth` CLI, with `login` (and `login --browser`), `logout`, `check-session` and `version`.
- A `captcha` extra, for legacy Captcha auto-solve on Python <=3.12, and an `lxml` extra, for `bs4_parser: lxml`.
- [Documentation](https://amazon-auth.readthedocs.io).

## [0.0.2](https://github.com/alexdlaird/amazon-auth/compare/0.0.1...0.0.2) - 2026-10-21

### Changed

- Placeholder description: being carved out of `amazon-orders`.

## [0.0.1](https://github.com/alexdlaird/amazon-auth/releases/tag/0.0.1) - 2026-10-21

### Added

- Placeholder release, reserving the `amazon-auth` name on PyPI.
