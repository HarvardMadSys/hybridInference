"""Mount a deployment's external experiment API behind the gateway credential.

The gateway controls who can reach the platform and provides experiment
storage, execution and administrator approval. A distribution decides what
may be proposed and which projections its researchers can read.
"""

from fastapi import APIRouter, Depends

from serving.servers.routers.research_auth import require_research_platform


def platform_router(routes: APIRouter) -> APIRouter:
    """Require the platform credential even for a newly added read endpoint."""
    router = APIRouter(
        prefix="/internal/research",
        tags=["research"],
        dependencies=[Depends(require_research_platform)],
    )
    router.include_router(routes)
    return router
