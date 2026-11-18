# Marekebisho ya Host header ya TradeCore

## Mabadiliko ya source code

- `tradecore/settings.py` sasa ina `ALLOWED_HOSTS` ya production yenye hosti kamili ya TradeCore kwa chaguo-msingi na inakataa wildcard `*` au wildcard ya subdomain kwenye production.
- `TRADECORE_APP_BASE_URL` ndiyo origin rasmi ya link zinazotumwa kwa wateja. Production default ni `https://tradecore.merontech.co.tz`.
- `pos_app/views.py` sasa hutengeneza link za risiti, ripoti za WhatsApp, na QR ya kuunganisha simu kutoka origin hii iliyowekwa, badala ya kutumia host ya ombi.

## Railway variables

Weka hizi kwenye Variables za service husika:

```text
DEBUG=False
ALLOWED_HOSTS=tradecore.merontech.co.tz
TRADECORE_APP_BASE_URL=https://tradecore.merontech.co.tz
```

Usiweke `ALLOWED_HOSTS=*`. Ikiwa service yako ina hosti nyingine halali, ongeza hosti hizo kamili kwenye orodha iliyotenganishwa kwa koma.

## Railway Edge Rule

`railway-edge-rules.json` ni mfano wa kukataa `Host` yoyote isipokuwa domain rasmi. Nakili yaliyomo kwenye Railway Service Settings → Edge → Edge Rules → Edit as JSON. Edge Rules huhitaji mpango unaoruhusu kipengele hicho na sheria hutumika kwa domaini zote zilizounganishwa na service. Ikiwa una Railway-provided domain au domaini nyingine halali, ongeza zote kwenye masharti kabla ya kuhifadhi.

## Kuthibitisha baada ya deployment

Ombi la kawaida la HTTP linapaswa kuelekezwa kwenye `https://tradecore.merontech.co.tz/`. Ombi lenye `Host: test.invalid` linapaswa kurudisha `403` na lisirudishe `Location: https://test.invalid/`.

Jaribu pia password reset kwa akaunti ya majaribio, na hakikisha link ya email ina hosti rasmi pekee.
