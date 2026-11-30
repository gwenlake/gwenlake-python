"""`/users/me` — who the credentials belong to, their plans, and the sessions
`gwenlake auth login` opens for one organization."""

from typing import Any, Dict, List, Optional

from gwenlake._resource import AsyncResource, Resource


class Users(Resource):

    def me(self) -> Dict[str, Any]:
        return self._json("GET", "/users/me")

    def plans(self) -> Any:
        return self._json("GET", "/users/me/plans")

    def sessions(self) -> List[Dict[str, Any]]:
        """The caller's live sessions — from a session, that one alone."""
        return self._list("GET", "/users/me/sessions")

    def open_session(self, organization: str, *, project: Optional[str] = None,
                     name: Optional[str] = None) -> Dict[str, Any]:
        """Trade a sign-in for a session bound to `organization` (a slug or an
        id), kept to `project` when one is named. The answer holds the
        session's `token`, shown this once. Only a sign-in may open one."""
        return self._json("POST", "/users/me/sessions",
                          json={"organization": organization, "project": project, "name": name})

    def end_session(self, session_id: str = "current") -> bool:
        """End a session; `current` is the one the client is using."""
        return self._ok("DELETE", f"/users/me/sessions/{session_id}")


class AsyncUsers(AsyncResource):

    async def me(self) -> Dict[str, Any]:
        return await self._json("GET", "/users/me")

    async def plans(self) -> Any:
        return await self._json("GET", "/users/me/plans")

    async def sessions(self) -> List[Dict[str, Any]]:
        """The caller's live sessions — from a session, that one alone."""
        return await self._list("GET", "/users/me/sessions")

    async def open_session(self, organization: str, *, project: Optional[str] = None,
                           name: Optional[str] = None) -> Dict[str, Any]:
        """Trade a sign-in for a session bound to `organization` (a slug or an
        id), kept to `project` when one is named. The answer holds the
        session's `token`, shown this once. Only a sign-in may open one."""
        return await self._json("POST", "/users/me/sessions",
                                json={"organization": organization, "project": project, "name": name})

    async def end_session(self, session_id: str = "current") -> bool:
        """End a session; `current` is the one the client is using."""
        return await self._ok("DELETE", f"/users/me/sessions/{session_id}")
