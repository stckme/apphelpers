# Common helper libraries for Python Apps

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/stckme/apphelpers)
[![PyPI](https://img.shields.io/pypi/v/apphelpers.svg)](https://pypi.python.org/pypi/apphelpers)
[![Travis CI](https://img.shields.io/travis/scrolltech/apphelpers.svg)](https://travis-ci.org/scrolltech/apphelpers)
[![Documentation Status](https://readthedocs.org/projects/apphelpers/badge/?version=latest)](https://apphelpers.readthedocs.io/en/latest/?badge=latest)
[![Updates](https://pyup.io/repos/github/scrolltech/apphelpers/shield.svg)](https://pyup.io/repos/github/scrolltech/apphelpers/)

Common helper libraries for Python Apps

* Free software: MIT license
* Documentation: https://apphelpers.readthedocs.io.

## Features

* TODO

## Development Setup

```bash
docker-compose up -d                      # PostgreSQL :5432 and Redis :6379
pip install -r requirements_dev.txt -e .  # Python 3.10+
export SETTINGS_DIR=.
pytest fastapi_tests
pytest tests
```

See `AGENTS.md` for architecture notes and contribution rules.

## Credits

This package was created with [Cookiecutter](https://github.com/audreyr/cookiecutter) and the [`audreyr/cookiecutter-pypackage`](https://github.com/audreyr/cookiecutter-pypackage) project template.
