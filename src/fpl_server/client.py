import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, TYPE_CHECKING

import httpx

from .models import Player, TransferPayload, BootstrapData

if TYPE_CHECKING:
    from .state import SessionStore

logger = logging.getLogger("fpl_client")

class FPLClient:
    BASE_URL = "https://fantasy.premierleague.com/api/"
    
    def __init__(self, store: Optional['SessionStore'] = None):
        self.session: httpx.AsyncClient | None = None
        self._session_loop: asyncio.AbstractEventLoop | None = None
        self.api_token: Optional[str] = None
        self.refresh_token: Optional[str] = None
        self.token_expires_at: Optional[float] = None
        self.cookies: Dict[str, str] = {}
        self.team_id: Optional[int] = None
        self.user_info: Optional[Dict[str, Any]] = None  # Store user info from /me
        self._store = store
        self._session_id: Optional[str] = None

    def set_api_token(
        self,
        token: str,
        *,
        refresh_token: Optional[str] = None,
        expires_at: Optional[float] = None,
    ):
        cleaned = token.strip()
        if cleaned.lower().startswith("bearer "):
            cleaned = f"Bearer {cleaned[7:].strip()}"
        else:
            cleaned = f"Bearer {cleaned}"
        self.api_token = cleaned
        if refresh_token is not None:
            self.refresh_token = refresh_token.strip() or None
        if expires_at is not None:
            self.token_expires_at = float(expires_at)

    def set_cookies(self, cookies: Dict[str, str]):
        self.cookies = dict(cookies)

    def to_session_dict(self) -> Dict[str, Any]:
        """Serialize authentication state (token, refresh_token, cookies, user info) for persistent storage."""
        return {
            "api_token": self.api_token,
            "refresh_token": self.refresh_token,
            "token_expires_at": self.token_expires_at,
            "cookies": dict(self.cookies),
            "team_id": self.team_id,
            "user_info": self.user_info,
        }

    @classmethod
    def from_session_dict(
        cls,
        data: Dict[str, Any],
        store: Optional['SessionStore'] = None,
    ) -> 'FPLClient':
        """Rehydrate an FPLClient from persisted session state."""
        client = cls(store=store)
        api_token = data.get("api_token")
        refresh_token = data.get("refresh_token")
        expires_at = data.get("token_expires_at")
        if api_token:
            client.set_api_token(
                api_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
            )
        elif refresh_token:
            client.refresh_token = str(refresh_token).strip() or None
            if expires_at is not None:
                client.token_expires_at = float(expires_at)
        cookies = data.get("cookies")
        if isinstance(cookies, dict):
            client.set_cookies(cookies)
        client.team_id = data.get("team_id")
        client.user_info = data.get("user_info")
        return client

    async def refresh_access_token(self) -> bool:
        """Refresh the FPL Bearer access token using the stored OIDC refresh_token."""
        if not self.refresh_token:
            return False
        from .auth import refresh_oidc_token

        try:
            data = await refresh_oidc_token(self.refresh_token)
            new_access = data.get("access_token")
            if not new_access:
                return False
            new_refresh = data.get("refresh_token") or self.refresh_token
            expires_in = data.get("expires_in")
            new_expires_at = (
                time.time() + float(expires_in) if expires_in is not None else None
            )
            self.set_api_token(
                str(new_access),
                refresh_token=str(new_refresh),
                expires_at=new_expires_at,
            )
            if self._store is not None and self._session_id:
                self._store.save_session(self._session_id, self)
            logger.info("Refreshed FPL access token via OIDC refresh_token.")
            return True
        except Exception as exc:
            logger.warning("Failed to refresh FPL access token: %s", exc)
            return False

    def _get_session(self) -> httpx.AsyncClient:
        current_loop = asyncio.get_running_loop()
        if self.session is not None and self._session_loop is not current_loop:
            raise RuntimeError(
                "FPLClient crossed an asyncio event-loop boundary without being closed."
            )
        if self.session is None:
            self.session = httpx.AsyncClient(
                headers={"User-Agent": "Mozilla/5.0"},
                cookies=self.cookies or None,
                timeout=30.0,
            )
            self._session_loop = current_loop
        return self.session

    async def _send_once(
        self,
        method: str,
        endpoint: str,
        data: dict = None,
        params: dict = None,
    ) -> httpx.Response:
        url = f"{self.BASE_URL}{endpoint}"
        session = self._get_session()
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Origin": "https://fantasy.premierleague.com",
            "Referer": "https://fantasy.premierleague.com/",
        }
        if self.api_token:
            headers["x-api-authorization"] = self.api_token
            headers["Authorization"] = self.api_token

        if method == "GET":
            return await session.get(url, headers=headers, params=params)
        # Transfer page referer helps some FPL checks
        if endpoint.startswith("transfers"):
            headers["Referer"] = "https://fantasy.premierleague.com/transfers"
        return await session.post(url, json=data, headers=headers)

    async def _request(self, method: str, endpoint: str, data: dict = None, params: dict = None) -> Any:
        # Proactively refresh if token is near expiry (within 60 seconds)
        if (
            self.refresh_token
            and self.token_expires_at is not None
            and time.time() >= self.token_expires_at - 60
        ):
            await self.refresh_access_token()

        response = await self._send_once(method, endpoint, data=data, params=params)

        # Retry once if FPL returned 401 and we have a refresh_token
        if response.status_code == 401 and self.refresh_token:
            if await self.refresh_access_token():
                response = await self._send_once(method, endpoint, data=data, params=params)

        if response.status_code >= 400:
            body = response.text
            try:
                detail = response.json()
                body = str(detail)
            except Exception:
                pass
            raise httpx.HTTPStatusError(
                f"FPL {response.status_code} on {endpoint}: {body[:800]}",
                request=response.request,
                response=response,
            )
        if response.status_code == 204 or not response.content:
            return {}
        return response.json()

    async def get_bootstrap_static(self):
        return await self.get_bootstrap_data()

    async def get_bootstrap_data(self) -> Dict[str, Any]:
        """Fetch fresh bootstrap data from API"""
        return await self._request("GET", "bootstrap-static/")
    
    async def get_fixtures(self) -> List[Dict[str, Any]]:
        """Fetch fixtures data from API"""
        return await self._request("GET", "fixtures/")
    
    async def get_element_summary(self, player_id: int) -> Dict[str, Any]:
        """
        Fetch detailed player summary including fixtures, history, and past seasons.
        
        Args:
            player_id: The FPL player ID (element ID)
            
        Returns:
            Dictionary containing fixtures, history, and history_past
        """
        return await self._request("GET", f"element-summary/{player_id}/")
    
    async def get_manager_entry(self, team_id: int) -> Dict[str, Any]:
        """
        Fetch FPL manager/team entry information.
        
        Args:
            team_id: The FPL manager's team ID (entry ID)
            
        Returns:
            Dictionary containing manager details, leagues, and team information
        """
        return await self._request("GET", f"entry/{team_id}/")
    
    async def get_league_standings(
        self,
        league_id: int,
        page_standings: int = 1,
        page_new_entries: int = 1,
        phase: int = 1
    ) -> Dict[str, Any]:
        """
        Fetch league standings for a classic league.
        
        Args:
            league_id: The league ID
            page_standings: Page number for standings (default: 1)
            page_new_entries: Page number for new entries (default: 1)
            phase: Phase/season number (default: 1)
            
        Returns:
            Dictionary containing league info and standings with entries
        """
        params = {
            'page_standings': page_standings,
            'page_new_entries': page_new_entries,
            'phase': phase
        }
        return await self._request(
            "GET",
            f"leagues-classic/{league_id}/standings/",
            params=params
        )
    
    async def get_manager_gameweek_picks(self, team_id: int, gameweek: int) -> Dict[str, Any]:
        """
        Fetch a manager's team picks for a specific gameweek.
        
        Args:
            team_id: The FPL manager's team ID (entry ID)
            gameweek: The gameweek number (event ID)
            
        Returns:
            Dictionary containing picks, automatic subs, and entry history for the gameweek
        """
        return await self._request("GET", f"entry/{team_id}/event/{gameweek}/picks/")
    
    async def get_me(self) -> Dict[str, Any]:
        """
        Fetch current user's information including their entry ID.
        This is called after authentication to get the user's team ID.
        
        Returns:
            Dictionary containing player info with entry ID
        """
        return await self._request("GET", "me/")

    async def get_players(self) -> List[Player]:
        """Get all players using in-memory bootstrap data"""
        # Use in-memory data if available
        if self._store and self._store.bootstrap_data:
            data = self._store.bootstrap_data
            teams = {t.id: t.name for t in data.teams}
            types = {t.id: t.singular_name_short for t in data.element_types}
            
            players = []
            for element in data.elements:
                # Convert ElementData to Player
                player = Player(
                    id=element.id,
                    web_name=element.web_name,
                    first_name=element.first_name,
                    second_name=element.second_name,
                    team=element.team,
                    element_type=element.element_type,
                    now_cost=element.now_cost,
                    form=element.form,
                    points_per_game=element.points_per_game,
                    news=element.news
                )
                player.team_name = teams.get(player.team, "Unknown")
                player.position = types.get(player.element_type, "Unk")
                players.append(player)
            return players
        
        # Load bootstrap into store then retry in-memory path
        if self._store is not None:
            await self._store.ensure_bootstrap_data(self)
            if self._store.bootstrap_data:
                return await self.get_players()
        logger.warning("Bootstrap data not loaded, fetching from API (no store)")
        data = await self.get_bootstrap_data()
        teams = {t['id']: t['name'] for t in data['teams']}
        types = {t['id']: t['singular_name_short'] for t in data['element_types']}
        players = []
        for p in data['elements']:
            filtered = {k: p[k] for k in (
                'id', 'web_name', 'first_name', 'second_name', 'team',
                'element_type', 'now_cost', 'form', 'points_per_game', 'news'
            ) if k in p}
            player = Player(**filtered)
            player.team_name = teams.get(player.team, "Unknown")
            player.position = types.get(player.element_type, "Unk")
            players.append(player)
        return players

    async def get_top_players_by_position(self) -> Dict[str, List[Dict[str, Any]]]:
        """
        Get top players by position based on points per game.
        Returns: {
            'GKP': [top 5 goalkeepers],
            'DEF': [top 20 defenders],
            'MID': [top 20 midfielders],
            'FWD': [top 20 forwards]
        }
        """
        if self._store is None:
            logger.warning("No session store available for top players")
            return {'GKP': [], 'DEF': [], 'MID': [], 'FWD': []}
        if self._store.bootstrap_data is None:
            await self._store.ensure_bootstrap_data(self)
        data = self._store.bootstrap_data
        if data is None:
            logger.warning("Bootstrap data still unavailable for top players")
            return {'GKP': [], 'DEF': [], 'MID': [], 'FWD': []}
        teams = {t.id: t.name for t in data.teams}
        types = {t.id: t.singular_name_short for t in data.element_types}
        
        # Group players by position
        players_by_position = {'GKP': [], 'DEF': [], 'MID': [], 'FWD': []}
        
        for element in data.elements:
            # Only include available players
            #if element.status != 'a':
            #    continue
                
            position = types.get(element.element_type, 'UNK')
            if position not in players_by_position:
                continue
            
            # Convert to float for sorting, handle 0.0 as string
            try:
                ppg = float(element.points_per_game) if element.points_per_game else 0.0
            except ValueError:
                ppg = 0.0
            
            player_data = {
                'id': element.id,
                'name': element.web_name,
                'full_name': f"{element.first_name} {element.second_name}",
                'team': teams.get(element.team, 'Unknown'),
                'price': element.now_cost / 10,
                'points_per_game': ppg,
                'total_points': getattr(element, 'total_points', 0),
                'form': element.form,
                'status': element.status,
                'news': element.news if element.news else ''
            }
            players_by_position[position].append(player_data)
        
        # Sort by points_per_game and take top N
        result = {
            'GKP': sorted(players_by_position['GKP'], key=lambda x: x['points_per_game'], reverse=True)[:5],
            'DEF': sorted(players_by_position['DEF'], key=lambda x: x['points_per_game'], reverse=True)[:20],
            'MID': sorted(players_by_position['MID'], key=lambda x: x['points_per_game'], reverse=True)[:20],
            'FWD': sorted(players_by_position['FWD'], key=lambda x: x['points_per_game'], reverse=True)[:20]
        }
        
        return result

    async def get_my_team(self, team_id: int) -> Dict[str, Any]:
        return await self._request("GET", f"my-team/{team_id}/")

    async def get_current_gameweek(self) -> int:
        data = await self.get_bootstrap_data()
        for event in data['events']:
            if event['is_next']:
                return event['id']
        return 38

    async def execute_transfers(self, payload: dict) -> Dict[str, Any]:
        """POST /api/transfers/. Accepts a raw dict matching FPL's expected body."""
        return await self._request("POST", "transfers/", data=payload)

    async def preview_and_confirm_transfers(self, payload: dict) -> Dict[str, Any]:
        """
        FPL transfer flow: POST with confirmed=False to validate, then confirmed=True to apply.
        Returns the final response. Raises with FPL error body on failure.
        """
        preview = dict(payload)
        preview["confirmed"] = False
        # Preview may return errors in body with 200 or 400
        try:
            preview_res = await self._request("POST", "transfers/", data=preview)
        except httpx.HTTPStatusError:
            raise
        # Apply
        apply = dict(payload)
        apply["confirmed"] = True
        return await self._request("POST", "transfers/", data=apply)

    async def save_my_team(
        self,
        team_id: int,
        picks: List[Dict[str, Any]],
        chip: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Save starting XI, bench order, captaincy, and optional chip.
        POST /api/my-team/{team_id}/
        picks items: element, position, is_captain, is_vice_captain
        (purchase_price/selling_price included when available from current team)
        chip: e.g. '3xc', 'bboost', 'freehit', 'wildcard' or None to clear/not set
        """
        payload: Dict[str, Any] = {"picks": picks, "chip": chip}
        return await self._request("POST", f"my-team/{team_id}/", data=payload)
        
    async def close(self):
        if self.session is not None:
            await self.session.aclose()
            self.session = None
            self._session_loop = None
