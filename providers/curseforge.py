import requests
import logging

logger = logging.getLogger(__name__)

class CurseForgeProvider:
    def __init__(self, api_key=None):
        # Using a public aggregator URL (placeholder example)
        self.api_base = "https://api.curseforge.com/v1" # Or a mirror
        self.headers = {"User-Agent": "WAM-Addon-Manager/1.0", "Accept": "application/json"}
        if api_key:
            self.headers["x-api-key"] = api_key
        self.timeout = 10
        self._cache = {}

    def search(self, query):
        if query in self._cache:
            return self._cache[query]

        logger.info(f"Searching CurseForge for {query}...")
        try:
            # 1. Try slug-based search first (highly accurate for exact names)
            url = f"{self.api_base}/mods/search"
            # Normalize slug (lowercase, replace spaces with dashes)
            slug = query.lower().replace(" ", "-").strip()
            params = {"gameId": 1, "classId": 1, "slug": slug}
            
            response = requests.get(url, params=params, headers=self.headers, timeout=self.timeout)
            if response.status_code == 200:
                json_data = response.json()
                data = json_data if isinstance(json_data, list) else json_data.get("data", [])
                if data:
                    self._cache[query] = json_data
                    return self._cache[query]

            # 2. Fall back to standard filter search
            params = {"gameId": 1, "classId": 1, "searchFilter": query, "sortMode": 2}
            response = requests.get(url, params=params, headers=self.headers, timeout=self.timeout)
            if response.status_code == 200:
                data = response.json()
                self._cache[query] = data
                return data
            else:
                try:
                    error_data = response.json()
                    logger.error(f"CurseForge API error: {response.status_code} - {error_data}")
                except:
                    logger.error(f"CurseForge API error: {response.status_code} - Raw response: {response.text[:500]}")
                
                if response.status_code == 403:
                    logger.error("Forbidden (403): This usually means your API key is invalid or not authorized for the Core API (which requires a separate application).")
        except requests.RequestException as e:
            logger.error(f"Network error searching CurseForge: {e}")
        return []

    def _get_latest_file_info(self, project_id):
        """Internal helper to fetch the latest file info for WoW Retail (ID 517)."""
        if project_id in self._cache:
             return self._cache[project_id]
             
        try:
            # gameVersionTypeId 517 is for WoW Retail
            url = f"{self.api_base}/mods/{project_id}/files"
            # Increase pageSize to find the latest Release version if newer Alpha/Beta exist
            params = {"gameVersionTypeId": 517, "pageSize": 20}
            response = requests.get(url, params=params, headers=self.headers, timeout=self.timeout)
            if response.status_code == 200:
                files = response.json().get("data", [])
                if files:
                    # Prefer Release (1) versions, fallback to whatever is first if no Release found
                    release_files = [f for f in files if f.get("releaseType") == 1]
                    file_info = release_files[0] if release_files else files[0]
                    self._cache[project_id] = file_info
                    return file_info
            else:
                try:
                    error_data = response.json()
                    logger.error(f"CurseForge API error fetching files for {project_id}: {response.status_code} - {error_data}")
                except:
                    logger.error(f"CurseForge API error fetching files for {project_id}: {response.status_code} - Raw response: {response.text[:500]}")
                
                if response.status_code == 403:
                    logger.error("Forbidden (403): This usually means your API key is invalid or not authorized for the Core API (which requires a separate application).")
        except requests.RequestException as e:
            logger.error(f"Network error fetching CurseForge files for {project_id}: {e}")
        return None

    def get_id_by_slug(self, slug):
        """Attempts to find the numeric project ID for a given slug."""
        logger.info(f"Resolving slug '{slug}' to ID...")
        try:
            url = f"{self.api_base}/mods/search"
            # gameId 1 is WoW. slug parameter might work, or searchFilter.
            params = {"gameId": 1, "slug": slug}
            response = requests.get(url, params=params, headers=self.headers, timeout=self.timeout)
            if response.status_code == 200:
                data = response.json().get("data", [])
                if data:
                    # Match by exact slug just in case
                    for mod in data:
                        if mod.get("slug") == slug:
                            return str(mod.get("id"))
            else:
                logger.error(f"CurseForge API error resolving slug: {response.status_code}")
        except requests.RequestException as e:
            logger.error(f"Network error resolving CurseForge slug: {e}")
        return None

    def get_latest_version(self, project_id):
        file_info = self._get_latest_file_info(project_id)
        if file_info:
            # Use fileId as version for reliability.
            return str(file_info.get("id"))
        return None

    def get_download_url(self, project_id):
        file_info = self._get_latest_file_info(project_id)
        if file_info:
            url = file_info.get("downloadUrl")
            if not url:
                # Fallback for restricted addons (allowModDistribution: false)
                # Pattern: https://edge.forgecdn.net/files/{id_high}/{id_low}/{filename}
                file_id = file_info.get("id")
                file_name = file_info.get("fileName")
                if file_id and file_name:
                    import urllib.parse
                    id_high = file_id // 1000
                    id_low = file_id % 1000
                    encoded_name = urllib.parse.quote(file_name)
                    url = f"https://edge.forgecdn.net/files/{id_high}/{id_low:03d}/{encoded_name}"
                    logger.info(f"Using CDN fallback URL for {project_id}: {url}")
            return url
        return None

    def get_website_url(self, project_id):
        """Returns the CurseForge website URL for the addon."""
        # Standard pattern, even if we don't have the slug, the ID-based URL usually redirects
        return f"https://www.curseforge.com/wow/addons/{project_id}"
