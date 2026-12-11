=======
History
=======

0.105.0 (unreleased)
--------------------
* Added Redis-backed API response caching for FastAPI endpoints (``@ep.cache``,
  ``APIFactory.setup_cache``, ``apphelpers.rest.cache.tick``); see
  ``docs/api_caching.md``
* ``@ep.cache`` only accepts JSON-safe parameter types (checked at import time),
  caps cached parameter combinations per function (``max_entries``, default 1000)
  and requires ``idle_ttl`` with ``ttl=None`` on functions with parameters
* Cached endpoints fall back to calling the handler when Redis is unavailable
* Python 3.10+ is required
* Removed Piccolo support (``apphelpers.db.piccolo``); Peewee and async Peewee
  are the supported ORMs. ``apphelpers.db.peewee_enabled`` was removed and
  ``APIFactory`` no longer creates ``*_with_dbtransaction`` routers

0.104.0 (2026-11-27)
--------------------
* Added support for Async Peewee

0.103.0 (2026-11-25)
--------------------
* Added support for SET operations in cached models

0.102.3 (2026-11-20)
--------------------
* Enabled support for hstore in Peewee database pool

0.102.2 (2026-11-02)
--------------------
* Refactored session handling for site bound sessions

0.102.1 (2026-09-18)
--------------------
* Replace deprecated setex with set
* Optimize set + expire calls with a single set(ex=timeout) call

0.102.0 (2026-07-27)
--------------------
* Improved session handling for site bound sessions

0.101.2 (2026-07-22)
--------------------
* Added get_count_with_expiry() to ReadWriteCachedModel

0.101.1 (2026-03-13)
--------------------
* Added support for Peewee>=4.0.1

0.101.0 (2026-01-29)
--------------------
* Added Facebook limited auth support
* Updated Apple auth to accept audience parameter
* Removed settings dependency from socialauth modules
* Cleaned up socialauth modules

0.100.2 (2026-01-20)
--------------------
* Made skip_authorization the default authorization decorator if sessions config is not set up
* Apple auth cleaning

0.100.1 (2025-12-12)
--------------------
* Improved syntax of ACL decorators for endpoints

0.100.0 (2025-12-11)
--------------------
* Removed login_required for auth_by_cookie_or_header
* Added skip_authorization decorator to mark endpoints that do not require authentication
* Added login_optional decorator for endpoints where login is optional
* Made login_required the default authorization decorator for FastAPI endpoints

0.99.1 (2025-10-31)
-------------------
* Fixed skip_dbtransaction option for FastAPI-Piccolo endpoints

0.99.0 (2025-08-07)
-------------------
* Added FormParams support for FastAPI
* Fixed auth_by_cookie_or_header

0.98.5 (2025-08-04)
-------------------
* Fixed raw_body directive for FastAPI
* Fixed extending BaseError.detail in FastAPI errors

0.98.4 (2025-08-01)
-------------------
* Added `bytes` type to BodyParams for FastAPI
* Fixed send_email bcc recipients type

0.98.3 (2025-07-29)
-------------------
* Fixed honeybadger modification of kwargs

0.98.2 (2025-07-22)
-------------------
* Added `file` type to BodyParams for FastAPI

0.98.1 (2025-07-02)
-------------------
* Fixed access wrapper failure if site_id is None
* Fixed requirement of `/` in the end of collection url

0.98.0 (2025-06-19)
-------------------
* Authentication by cookie or header for FastAPI
* Unpacking POST/PUT request body for FastAPI

0.97.1 (2025-03-24)
-------------------
* Added argument `port` and `sslmode` to peewee.create_pgdb_pool
* Added support for settings.APP_LOGGER.LOGDIR

0.97.0 (2025-02-18)
-------------------
* Added async cached models.
* Added async session handling for FastAPI.
* Added skip_dbtransaction option for endpoints.

0.96.4 (2025-01-10)
-------------------
* Fixed peewee dbtransaction pool for fastapi.

0.96.3 (2024-10-07)
-------------------
* Fixed peewee dbtransaction for fastapi.

0.96.2 (2024-10-07)
-------------------
* Removed deprecated peewee autorollback option.

0.96.1 (2024-09-26)
-------------------
* Added annotated fastapi dependencies.

0.96.0 (2024-07-25)
-------------------
* Possible fix for Honeybadger exception masking the actual exceptions.
* Honeybadger 403 errors will not be raised anymore.
* Improved FastAPI honeybadger integration.

0.95.1 (2024-07-02)
-------------------
* Added socialauth.goog.fetch_info_using_jwt for fetching user info using Google JWT

0.95.0 (2024-06-18)
-------------------
* Won't rotate logs by default. Pass `rotate=True`.

0.94.0 (2024-03-06)
-------------------
* Added support for Piccolo ORM

0.93.1 (2023-01-20)
-------------------
* Fixed get_by_secondary_key of CachedModel

0.93.0 (2023-01-19)
-------------------
* Added secondary_key support for CachedModel

0.92.3 (2023-01-15)
-------------------
* Added @response_model for FastAPI endpoints

0.92.2 (2023-12-26)
-------------------
* Fixed operation_id generation

0.92.1 (2023-12-24)
-------------------
* Fixed _get_matched_keys access for ReadOnlyCachedModel

0.92.0 (2023-12-23)
-------------------
* site_ctx implementation for FastAPI
* user_agent directive for FastAPI & Hug
* ignore_site_ctx implementation for FastAPI & Hug
* count_matched_keys implementation for ReadOnlyCachedModel

0.91.0 (2023-12-22)
-------------------
* Breaking: moved apphelpers.sessions.whoami to apphelpers.rest.{hug/fastapi}.whoami
* New convenient decorators in apphelpers.rest.endpoint
* any_group_required and all_groups_required implementation for FastAPI
* Improved errors
* Other improvements and fixes
* Moved CI from travis to github actions

0.90.0 (2023-10-16)
-------------------
* Support for FastAPI framework.

0.34.2 (2023-09-04)
-------------------
* Email INTERNAL_EMAIL_DOMAINS will also restrict bcc email recipients.
* Fixed typo

0.34.0 (2023-09-01)
-------------------

* settings.INTERNAL_EMAIL_DOMAINS must me defined for email sending safety in
  non-prod env.
  e.g. INTERNAL_EMAIL_DOMAINS = ['example.com', 'example.org']
  allows sending emails to only address ending with example.com or example.org

0.33.5 (2023-08-08)
-------------------
* Reusable utility `format_msg` added in email module to format email message

0.33.4 (2023-08-08)
-------------------
* Support for optionally addding headers added to email message

0.33.3 (2023-08-04)
-------------------
* For site-bound sessions, restrict access if site_id is missing

0.33.2 (2023-07-20)
-------------------
* session destroy fix for site-bound sessions

0.33.1 (2023-07-20)
-------------------
* site_id check fix for site-bound sessions

0.33.0 (2023-05-23)
-------------------
* Support for new directives: user_groups, user_site_groups, user_site_ctx
* Ambiguously named groups_required decorator is now replaced with any_group_required
* New decorator: all_groups_required

0.32.1 (2023-04-18)
-------------------
* Support for resyncing & destroying context bound session

0.32.0 (2023-04-11)
-------------------
* Support for context bound sessions

0.31.2 (2022-12-15)
-------------------
* Implement ReadWriteCachedModel.decrement()

0.31.1 (2022-09-20)
-------------------
* Extend sesion timeout fix for lookup key
* Implement sessions.sid2uid()

0.31.0 (2022-08-08)
-------------------
* Rename Config directive MD_* to SMTP_*

0.21.1 (2022-06-09)
-------------------
* Fix for SMTP+SSL connection

0.21.0 (2022-05-18)
-------------------
* applogger: general purpose application logging

0.20.0 (2022-04-29)
-------------------
* Support for custom authorizaion

0.19.1 (2021-10-07)
-------------------

* Report function args in honeybadger context

0.9.2 (2019-05-20)
------------------

* New options `groups_forbidden` and `groups_required` to secure API access

0.1.0 (2019-03-24)
------------------

* First release on PyPI.
