"""Region and district options for the public TradeCore feedback form.

The list follows Tanzania's 2022 census administrative geography and can be
updated centrally as administrative boundaries change.
"""

TANZANIA_LOCATIONS = {
    "Arusha": ["Arusha", "Arusha City", "Karatu", "Longido", "Meru", "Monduli", "Ngorongoro"],
    "Dar es Salaam": ["Ilala", "Kigamboni", "Kinondoni", "Temeke", "Ubungo"],
    "Dodoma": ["Bahi", "Chamwino", "Chemba", "Dodoma City", "Kondoa", "Kongwa", "Mpwapwa"],
    "Geita": ["Bukombe", "Chato", "Geita", "Mbogwe", "Nyang'hwale"],
    "Iringa": ["Iringa", "Kilolo", "Mafinga", "Mufindi"],
    "Kagera": ["Biharamulo", "Bukoba", "Karagwe", "Kyerwa", "Missenyi", "Muleba", "Ngara"],
    "Katavi": ["Mlele", "Mpanda", "Mpimbwe", "Nsimbo", "Tanganyika"],
    "Kigoma": ["Buhigwe", "Kakonko", "Kasulu", "Kasulu Town", "Kibondo", "Kigoma", "Kigoma/Ujiji", "Uvinza"],
    "Kilimanjaro": ["Hai", "Moshi", "Moshi Municipal", "Mwanga", "Rombo", "Same", "Siha"],
    "Lindi": ["Kilwa", "Lindi", "Lindi Municipal", "Liwale", "Nachingwea", "Ruangwa"],
    "Manyara": ["Babati", "Babati Town", "Hanang'", "Kiteto", "Mbulu", "Mbulu Town", "Simanjiro"],
    "Mara": ["Bunda", "Bunda Town", "Butiama", "Musoma", "Musoma Municipal", "Rorya", "Serengeti", "Tarime", "Tarime Town"],
    "Mbeya": ["Busokelo", "Chunya", "Kyela", "Mbarali", "Mbeya", "Mbeya City", "Rungwe"],
    "Morogoro": ["Gairo", "Ifakara Town", "Kilombero", "Kilosa", "Malinyi", "Mlimba", "Morogoro", "Morogoro Municipal", "Mvomero", "Ulanga"],
    "Mtwara": ["Masasi", "Masasi Town", "Mtwara", "Mtwara Municipal", "Nanyamba Town", "Newala", "Tandahimba"],
    "Mwanza": ["Buchosa", "Ilemela", "Kwimba", "Magu", "Misungwi", "Nyamagana", "Sengerema", "Ukerewe"],
    "Njombe": ["Ludewa", "Makambako Town", "Makete", "Njombe", "Wanging'ombe"],
    "Pwani": ["Bagamoyo", "Chalinze", "Kibaha", "Kibaha Municipal", "Kibiti", "Kisarawe", "Mafia", "Mkuranga", "Rufiji"],
    "Rukwa": ["Kalambo", "Nkasi", "Sumbawanga", "Sumbawanga Municipal"],
    "Ruvuma": ["Mbinga", "Mbinga Town", "Namtumbo", "Nyasa", "Songea", "Songea Municipal", "Tunduru"],
    "Shinyanga": ["Kahama", "Kahama Municipal", "Kishapu", "Msalala", "Shinyanga", "Shinyanga Municipal", "Ushetu"],
    "Simiyu": ["Bariadi", "Bariadi Town", "Busega", "Itilima", "Maswa", "Meatu"],
    "Singida": ["Ikungi", "Iramba", "Itigi", "Manyoni", "Mkalama", "Singida", "Singida Municipal"],
    "Songwe": ["Ileje", "Mbozi", "Momba", "Songwe", "Tunduma Town"],
    "Tabora": ["Igunga", "Kaliua", "Nzega", "Nzega Town", "Sikonge", "Tabora", "Tabora Municipal", "Urambo", "Uyui"],
    "Tanga": ["Bumbuli", "Handeni", "Handeni Town", "Kilindi", "Korogwe", "Korogwe Town", "Lushoto", "Mkinga", "Muheza", "Pangani", "Tanga City"],
    "Kaskazini Pemba": ["Micheweni", "Wete"],
    "Kusini Pemba": ["Chake Chake", "Mkoani"],
    "Kaskazini Unguja": ["Kaskazini A", "Kaskazini B"],
    "Kusini Unguja": ["Kati", "Kusini"],
    "Mjini Magharibi": ["Magharibi A", "Magharibi B", "Mjini"],
}
