===========================
Building on ``amazon-auth``
===========================

``amazon-auth`` is meant to be built on: a package that reads more of Amazon's website, like |amazon-orders|_, gets
sign-in, the session, challenges, and the config file from ``amazon-auth``, and extends each by subclassing it. Every
class on this page is meant to be subclassed this way.

.. _downstream-available-packages:

Available Packages
------------------

- |amazon-orders|_: A Python library (and CLI) for Amazon order history, line items, and transactions

.. note::

    Packages other than ``amazon-orders`` are built, published, and maintained by their own authors. See
    `Getting Listed`_ to have yours added to these docs.

Config
------

Subclass :class:`~amazonauth.conf.AmazonAuthConfig` to add your package's config keys, and its default class paths
for :ref:`Constants and Selectors <downstream-constants-and-selectors>`. Set ``PACKAGE_NAME`` so messages that suggest
installing an extra name your package:

.. code:: python

    from amazonauth.conf import AmazonAuthConfig


    class MyPackageConfig(AmazonAuthConfig):
        PACKAGE_NAME = "my-package"

        @staticmethod
        def default_data():
            return {
                **AmazonAuthConfig.default_data(),
                "constants_class": "mypackage.constants.Constants",
                "selectors_class": "mypackage.selectors.Selectors",
                "page_size": 20,
            }

Each key can then be set in the config file, passed in ``data``, or set with an ``AMAZON_<KEY>`` environment variable,
like ``amazon-auth``'s own.

Session
-------

Subclass :class:`~amazonauth.session.AmazonSession` and set ``CONFIG_CLASS``, so ``AmazonSession()`` with no config
builds yours. Your users then need only your package's import:

.. code:: python

    from amazonauth import session

    from mypackage.conf import MyPackageConfig


    class AmazonSession(session.AmazonSession):
        CONFIG_CLASS = MyPackageConfig

A package with no config keys of its own doesn't need either subclass, and can use ``amazon-auth``'s
:class:`~amazonauth.session.AmazonSession` as it is.

.. _downstream-constants-and-selectors:

Constants and Selectors
-----------------------

Subclass :class:`~amazonauth.constants.AuthConstants` for your package's URLs and formats, and
:class:`~amazonauth.selectors.AuthSelectors` for its CSS selectors, and name them as the defaults in your config (see
`Config`_). URLs that depend on the Amazon site go in
:func:`~amazonauth.constants.AuthConstants.apply_domain`, after ``amazon-auth``'s own:

.. code:: python

    from amazonauth.constants import AuthConstants


    class Constants(AuthConstants):
        SUBSCRIPTIONS_URL = f"{AuthConstants.BASE_URL}/subscriptions"

        def apply_domain(self, domain):
            super().apply_domain(domain)
            self.SUBSCRIPTIONS_URL = f"{self.BASE_URL}/subscriptions"

Command Line Interfaces
-----------------------

``amazon-auth`` has no command line of its own. A `Click <https://click.palletsprojects.com>`_ CLI built on it can
register its ``login``, ``logout`` and ``check-session`` commands, which read the session from
``ctx.obj["amazon_session"]``:

.. code:: python

    import click

    from amazonauth.cli import IOClick, check_session, login, logout

    from mypackage.session import AmazonSession


    @click.group()
    @click.pass_context
    def my_cli(ctx):
        ctx.ensure_object(dict)
        ctx.obj["amazon_session"] = AmazonSession(io=IOClick())


    my_cli.add_command(login)
    my_cli.add_command(logout)
    my_cli.add_command(check_session)

Shared Session and Config
-------------------------

Every package built on ``amazon-auth`` reads the same config file and session, in ``~/.config/amazonorders``, so
signing in once, with any of them, signs in all of them. A config file another package saved may name its own classes;
if one of those packages isn't installed, ``amazon-auth`` falls back to the default for that key, with a warning.

Testing
-------

To set up the tests that `Getting Listed`_ requires:

- Save pages from Amazon (anonymized) and test against them, parsing the saved HTML offline.
- Run the integration test from your package's own repo, with the account's credentials stored as secrets, so a change
  on Amazon's side is caught before your users find it. Running it more often than weekly signs in more often, which
  makes Amazon more likely to challenge the login. Start from the
  `integration.yml <https://github.com/alexdlaird/amazon-orders/blob/main/.github/workflows/integration.yml>`_
  workflow in ``amazon-orders``.

Getting Listed
--------------

To be listed in `Available Packages`_, a package must:

- Be published on PyPI.
- Say near the top of its README that it's built on ``amazon-auth``, with a link to these docs.
- Be tested against real pages saved from Amazon (anonymized), not generated ones.
- Run an integration test against the live site at least weekly, and keep it passing.

Every package built on ``amazon-auth`` handles the user's credentials and shares one session, so a package that gets
the account challenged or flagged does so for all of them. A package must also:

- Be open source, under an `OSI-approved <https://opensource.org/licenses>`_ license, so its handling of credentials
  can be audited.
- Require ``amazon-auth`` up to its next major version (e.g. ``amazon-auth>=1.0.0,<2``).
- Sign in only through ``amazon-auth``'s session (registering its ``login``, ``logout``, and ``check-session``
  commands for a CLI), and never store credentials anywhere else.
- Only read from Amazon, and never change anything in the account.
- Keep its requests modest: no bulk crawling, and any paging or batching documented and bounded.

Once it does, `request a link <https://github.com/alexdlaird/amazon-auth/issues/new?template=new-package.yml>`_ and
we'll add it. A listed package stays listed while it's maintained: its integration run keeps passing, and issues about
it get a response. If its integration run stays broken, or an issue goes unanswered, for more than 30 days, we'll pause
the listing until it's back on track.
