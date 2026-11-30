# TradeCore: hatua za mwisho za SEO

## URL rasmi

Ukurasa mkuu wa umma wa TradeCore ni:

https://tradecore.merontech.co.tz/

Dashboard ya programu iko `https://tradecore.merontech.co.tz/dashboard/`. Viungo vya ndani vinavyotumia jina la URL la Django `dashboard` vinafuata njia hii mpya, na PWA imewekwa kuanza kwenye `/dashboard/`.

Mipangilio ya canonical, Open Graph, robots.txt na sitemap inatumia origin hii:

TRADECORE_PUBLIC_SITE_URL=https://tradecore.merontech.co.tz

Ikiwa hosting ina variable ya zamani yenye https://merontech.co.tz, ibadilishe iwe origin iliyo juu. Hakikisha ALLOWED_HOSTS inaruhusu tradecore.merontech.co.tz.

## Baada ya kupeleka toleo hili

1. Endesha python manage.py collectstatic --noinput ili picha mpya ya landing page iwekwe kwenye static files.
2. Fungua https://tradecore.merontech.co.tz/ na uhakikishe landing page inafunguka. Ukurasa wa zamani `/tradecore/` bado unapatikana kama njia ya ziada.
3. Hakikisha https://tradecore.merontech.co.tz/robots.txt, /sitemap.xml na /llms.txt zinafunguka.
4. Kwenye Google Search Console, thibitisha umiliki wa tradecore.merontech.co.tz, wasilisha https://tradecore.merontech.co.tz/sitemap.xml, kisha tumia URL Inspection kuomba ukurasa mkuu ukaguliwe na kuingizwa kwenye index. Ikiwa unathibitisha kwa HTML meta tag, weka thamani ya tag hiyo kwenye GOOGLE_SITE_VERIFICATION; uthibitishaji wa DNS hauhitaji variable hiyo.
5. Kwa ChatGPT Search, robots.txt inaruhusu OAI-SearchBot kwenye landing page na picha zake. Hakikisha CDN/WAF ya nje inaruhusu IP ranges rasmi za OpenAI.

## Video ya demo

Weka video ya demo kwenye `static/tradecore_demo.mp4` au `static/tradecore_demo.webm`, kisha peleka mabadiliko na endesha `python manage.py collectstatic --noinput`. Landing page itabadilisha sehemu ya video kutoka poster kwenda player yenye controls. Hifadhi video ikiwa imebanwa vizuri kwa wavuti ili ukurasa ubaki mwepesi.

llms.txt inatoa muhtasari wa TradeCore kwa zana zinazousoma; faili hiyo pekee haihakikishi kuonekana kwenye Google au majibu ya AI. Kurasa lazima ziweze kufikiwa na crawler, na injini za utafutaji huchagua zenyewe kama na lini zitaonyesha ukurasa. Angalia [mwongozo wa Google kuhusu canonical URL](https://developers.google.com/search/docs/crawling-indexing/canonicalization), [kuwasilisha sitemap](https://developers.google.com/search/docs/crawling-indexing/sitemaps/build-sitemap) na [mwongozo wa OpenAI crawlers](https://developers.openai.com/api/docs/bots).
