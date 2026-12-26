# Search for Agents: https://usnewsmap.com/.well-known/search answers an agent's question with passages from the
# site's own pages (README.md, "Search for Agents"). It doesn't search the newspapers; /v1 and /mcp do that.
#
# The provider has no field for the hostname an instance answers, so scripts/ci/link-search-for-agents.sh sets
# that after each apply. An update from here leaves the field out, which keeps the link.
resource "cloudflare_ai_search_instance" "site" {
  account_id = var.account_id
  namespace  = "default"
  id         = "search-for-agents-${local.zone_id}" # the dashboard's own name for it
  type       = "web-crawler"
  source     = "https://usnewsmap.com"

  # Only the pages sitemap.xml lists: the site's information pages and the curated examples. The dashboard's
  # default follows every link and sitemap, up to 100,000 pages, and ingestion is billed by the token.
  source_params = {
    web_crawler = {
      parse_type = "sitemap"
      parse_options = {
        specific_sitemaps = ["https://usnewsmap.com/sitemap.xml"]
        # The information pages and blog posts have no text until their scripts run.
        use_browser_rendering = true
        # Rendering an example runs its search. The API leaves crawlers out of the search log and page views by
        # their user agent (is_bot in crates/usnm-api/src/routes/beacon.rs); this says so a second way.
        include_headers = { DNT = "1" }
      }
    }
  }
  sync_interval = 86400

  index_method  = { vector = true, keyword = true }
  rewrite_query = false
  reranking     = false

  # The similarity cache would keep visitors' questions for two days.
  cache = false
}

resource "cloudflare_zone_setting" "search_for_agents" {
  zone_id    = local.zone_id
  setting_id = "search_for_agents"
  value      = "on"

  depends_on = [cloudflare_ai_search_instance.site]
}

output "search_for_agents_instance" {
  description = "The AI Search instance scripts/ci/link-search-for-agents.sh links to the site."
  value       = cloudflare_ai_search_instance.site.id
}
