HybridInference
===============

HybridInference is an open-source gateway for large language models. It puts
one OpenAI-compatible API in front of your inference servers (vLLM, SGLang,
Ollama or anything else that speaks the OpenAI API) and your hosted provider
accounts.

Users ask for a *model id*, and the gateway picks the *endpoint* that answers,
so it can split traffic across routes, avoid a struggling endpoint, and price
and log every request.

These pages cover the software, not any one deployment.

Pick your guide
---------------

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - Guide
     - Read it if you
   * - :doc:`user/index`
     - have an account on a gateway and want to send requests, run batches,
       connect Claude Code or build an application on it.
   * - :doc:`operator/index`
     - want to install, configure and run a gateway.
   * - :doc:`developer/index`
     - want to change the gateway's code.

The :doc:`glossary` explains *route*, *endpoint*, *distribution* and the other
terms.

What you get
------------

- **An OpenAI-compatible API**: ``/v1/chat/completions``, ``/v1/embeddings``,
  ``/v1/responses``, ``/v1/models`` and the Batch API (``/v1/files``,
  ``/v1/batches``), plus Anthropic's Messages API at ``/v1/messages`` and
  ``/anthropic/v1/messages``.
- **Routing**: a router per model, weighted selection, fallback and a circuit
  breaker per endpoint.
- **Adapters**: a generic OpenAI-compatible one, which also serves local
  servers, plus OpenRouter, Anthropic, Claude on Google Vertex and Gemini.
- **A console**: a Next.js app for sign-up, API keys, usage, request history
  and a chat playground, with an admin area for users, providers, models,
  routing and settings.
- **Postgres**: one database for accounts, API keys, the request log and the
  gateway's configuration.

About the project
-----------------

HybridInference is developed by the `Harvard MadSys Lab
<https://juncheng.seas.harvard.edu/>`_ at the Harvard John A. Paulson School of
Engineering and Applied Sciences under the `MIT license
<https://github.com/HarvardMadSys/hybridInference/blob/main/LICENSE>`_.

The gateway integrates two MIT-licensed libraries you can also use independently.

- `RouteWise <https://github.com/HarvardMadSys/RouteWise>`_ (EuroSys '27)
  selects a provider for each request based on price and measured latency.
- `Nimbus <https://github.com/HarvardMadSys/Nimbus>`_ decides which requests
  your GPUs can serve within your latency targets and when to start them.

The source and `contributors
<https://github.com/HarvardMadSys/hybridInference/graphs/contributors>`_ are at
`github.com/HarvardMadSys/hybridInference
<https://github.com/HarvardMadSys/hybridInference>`_. Report bugs and questions
on the `issue tracker <https://github.com/HarvardMadSys/hybridInference/issues>`_.

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: User Guide

   user/index
   user/api
   user/claude-code-setup
   user/batches
   user/api-key-authorization
   user/organizations

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: Operator Guide: Getting Started

   operator/index
   operator/router-tutorial
   operator/installation
   operator/configuration

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: Operator Guide: Models and Routing

   operator/adding-models
   operator/add-local-model
   operator/routing
   operator/batches
   operator/experiments

.. toctree::
   :hidden:
   :maxdepth: 2
   :caption: Operator Guide: Accounts and Access

   operator/sso
   operator/organizations
   operator/api-key-authorization
   operator/research-platform
   operator/trusted-proxies-and-client-ips

.. toctree::
   :hidden:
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
   :hidden:
   :maxdepth: 2
   :caption: Operator Guide: Understanding Your Users

   operator/usage-insights
   operator/active-hours
   operator/automation-score
   operator/user-portraits
   operator/user-tags
   operator/join-codes
   operator/duplicate-accounts

.. toctree::
   :hidden:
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
   :hidden:
   :maxdepth: 1
   :caption: Reference

   glossary
