HybridInference
===============

HybridInference is an open-source gateway for large language models. You give
it your inference servers (vLLM, SGLang, Ollama or anything else that speaks the
OpenAI API) and your hosted provider accounts, and it gives your users a single
OpenAI-compatible API in front of all of them.

Your users ask for a *model id*. The gateway decides which *endpoint* answers.
Because one model id can have several routes behind it, the gateway can split
traffic between them, move away from an endpoint that is struggling, and price
and log every request, all while your users keep sending the same id.

These pages describe the gateway software, not any particular deployment of it.
Which models a gateway offers, and how you get an account on it, is up to the
people who run it.

Pick your guide
---------------

The documentation is split by what you want to do.

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Guide
     - Read it if you
   * - :doc:`user/index`
     - have an account on a HybridInference gateway and want to call it: send
       requests, run batches, connect Claude Code or build an application on
       top of it.
   * - :doc:`operator/index`
     - want to install, configure and run a gateway of your own, for yourself
       or for other people.
   * - :doc:`developer/index`
     - want to change the gateway's code: fix a bug, add a provider or a
       routing strategy, or send a patch.

Not sure which words mean what? The :doc:`glossary` explains *route*,
*endpoint*, *distribution* and the rest.

What you get
------------

- **An OpenAI-compatible API**: ``/v1/chat/completions``, ``/v1/embeddings``,
  ``/v1/responses``, ``/v1/models`` and the Batch API (``/v1/files``,
  ``/v1/batches``), plus Anthropic's Messages API at ``/v1/messages`` and
  ``/anthropic/v1/messages``.
- **Routing**: a router for each model, weighted selection, fallback to the next
  route, and a circuit breaker for each endpoint.
- **Adapters**: a generic OpenAI-compatible adapter, which also serves your local
  servers, and dedicated adapters for OpenRouter, Anthropic, Claude on Google
  Vertex and Gemini.
- **A console**: a Next.js app where people sign up, manage API keys, check
  their usage and request history and try models in a chat playground, with an
  admin area for users, providers, models, routing and settings.
- **Postgres**: accounts, API keys, the request log and the gateway's own
  configuration all live in one database.

About the project
-----------------

HybridInference is developed by the `Harvard MadSys Lab
<https://juncheng.seas.harvard.edu/>`_ at the Harvard John A. Paulson School of
Engineering and Applied Sciences and published under the `MIT license
<https://github.com/HarvardMadSys/hybridInference/blob/main/LICENSE>`_. Its
RouteWise router is the subject of the lab's EuroSys '27 paper and ships
separately as the MIT-licensed `llm-routewise
<https://github.com/HarvardMadSys/RouteWise>`_ library; this gateway is its
production reference integration.

The source is at `github.com/HarvardMadSys/hybridInference
<https://github.com/HarvardMadSys/hybridInference>`_, and its `contributors page
<https://github.com/HarvardMadSys/hybridInference/graphs/contributors>`_ lists
everyone who has landed a change. Found a bug or have a question? Open an issue
on the `issue tracker <https://github.com/HarvardMadSys/hybridInference/issues>`_.

.. toctree::
   :maxdepth: 2
   :caption: User Guide

   user/index
   user/api
   user/claude-code-setup
   user/batches
   user/api-key-authorization
   user/organizations

.. toctree::
   :maxdepth: 2
   :caption: Operator Guide: Getting Started

   operator/index
   operator/router-tutorial
   operator/installation
   operator/configuration

.. toctree::
   :maxdepth: 2
   :caption: Operator Guide: Models and Routing

   operator/adding-models
   operator/add-local-model
   operator/routing
   operator/batches
   operator/experiments

.. toctree::
   :maxdepth: 2
   :caption: Operator Guide: Accounts and Access

   operator/sso
   operator/organizations
   operator/api-key-authorization
   operator/research-platform
   operator/trusted-proxies-and-client-ips

.. toctree::
   :maxdepth: 2
   :caption: Operator Guide: Running a Gateway

   operator/deployment
   operator/releases
   operator/database
   operator/distribution-customization
   operator/accounting
   operator/alert-history
   operator/openinfra
   operator/rag-chat

.. toctree::
   :maxdepth: 2
   :caption: Operator Guide: Understanding Your Users

   operator/usage-insights
   operator/active-hours
   operator/automation-score
   operator/user-portraits
   operator/user-tags
   operator/duplicate-accounts

.. toctree::
   :maxdepth: 2
   :caption: Developer Guide

   developer/index
   developer/architecture
   developer/routing-internals
   developer/provider-adapters
   developer/backend-extensions
   developer/site-ui-modules
   developer/public-path-table
   developer/contributing
   developer/development-process
   developer/translations

.. toctree::
   :maxdepth: 1
   :caption: Reference

   glossary
