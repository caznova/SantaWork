"""Multi-client skill resolver (isolated staging implementation, stages A-D).

Plan mapping (plan filenames -> actual, adapted for the required isolation from
the live skill_resolver package the running laptop service imports):

  plan: skill_resolver/client_contract.py    -> multi_client_resolver/compatibility.py (ClientRegistration)
  plan: skill_resolver/compatibility.py      -> multi_client_resolver/compatibility.py
  plan: skill_resolver/source_inventory.py   -> multi_client_resolver/source_inventory.py
  plan: skill_resolver/shared_ingest.py      -> multi_client_resolver/shared_ingest.py
  plan: skill_resolver/service_api.py        -> multi_client_resolver/service_api.py
  plan: skill_resolver/client_cache.py       -> multi_client_resolver/client_cache.py
  plan: deploy/remote_provider.py            -> multi_client_resolver/remote_provider.py
  plan: deploy/multi_client/ (new area)      -> deploy/multi_client/ (templates, smoke, README)
  plan: tests/test_client_contract.py,
        tests/test_compatibility.py,
        tests/test_source_inventory.py       -> tests/test_multi_client_contract_compatibility_inventory.py
  plan: tests/test_shared_ingest.py          -> tests/test_multi_client_shared_ingest.py
  plan: tests/test_service_api.py            -> tests/test_multi_client_service_api.py
  plan: tests/test_remote_provider.py,
        tests/test_client_cache.py           -> tests/test_multi_client_remote_provider_and_cache.py

The plan's suggestion to *extend* skill_resolver/shortlist_service.py and
production_sync.py was overridden by the dispatch instruction to avoid mutating
modules the live service imports: equivalent exact-candidate-set ranking and
ingestion behavior is provided here with its own tests. The ONLY runtime reuse
of the live package is a side-effect-free import of
skill_resolver.shortlist_service.LoopbackEmbedding (the existing metadata
embedding client) inside service_api.make_embedding_adapter.
"""
__all__ = []
