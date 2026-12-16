"""Cities that get their own Google landing page at /physiotherapist-in-<slug>.

To add a city, add one entry to CITIES. Fields:
  slug     - lowercase URL part, e.g. "navi-mumbai" -> /physiotherapist-in-navi-mumbai
  name     - name shown on the page
  state    - Indian state or union territory
  aliases  - other spellings physios type in their profile's City box (matched
             case-insensitively, ignoring spaces at the ends). The name is always included.
  pin      - an example PIN code for the search box
  areas    - a few well-known localities, used in the page text
"""

CITIES = [
    {"slug": "ahmedabad", "name": "Ahmedabad", "state": "Gujarat", "aliases": ["amdavad", "ahemdabad", "ahmadabad"],
     "pin": "380001", "areas": ["Navrangpura", "Satellite", "Maninagar", "Bopal", "Vastrapur"]},
    {"slug": "mumbai", "name": "Mumbai", "state": "Maharashtra", "aliases": ["bombay"],
     "pin": "400001", "areas": ["Andheri", "Bandra", "Borivali", "Dadar", "Powai"]},
    {"slug": "delhi", "name": "Delhi", "state": "Delhi", "aliases": ["new delhi"],
     "pin": "110001", "areas": ["Dwarka", "Rohini", "Lajpat Nagar", "Saket", "Karol Bagh"]},
    {"slug": "bangalore", "name": "Bangalore", "state": "Karnataka", "aliases": ["bengaluru", "banglore"],
     "pin": "560001", "areas": ["Koramangala", "Indiranagar", "Whitefield", "Jayanagar", "HSR Layout"]},
    {"slug": "chennai", "name": "Chennai", "state": "Tamil Nadu", "aliases": ["madras"],
     "pin": "600001", "areas": ["T. Nagar", "Adyar", "Anna Nagar", "Velachery", "Tambaram"]},
    {"slug": "hyderabad", "name": "Hyderabad", "state": "Telangana", "aliases": ["secunderabad"],
     "pin": "500001", "areas": ["Banjara Hills", "Gachibowli", "Kukatpally", "Madhapur", "Secunderabad"]},
    {"slug": "pune", "name": "Pune", "state": "Maharashtra", "aliases": ["poona"],
     "pin": "411001", "areas": ["Kothrud", "Hinjewadi", "Baner", "Viman Nagar", "Hadapsar"]},
    {"slug": "kolkata", "name": "Kolkata", "state": "West Bengal", "aliases": ["calcutta"],
     "pin": "700001", "areas": ["Salt Lake", "Park Street", "Ballygunge", "New Town", "Behala"]},
    {"slug": "jaipur", "name": "Jaipur", "state": "Rajasthan", "aliases": [],
     "pin": "302001", "areas": ["Malviya Nagar", "Vaishali Nagar", "Mansarovar", "C-Scheme", "Raja Park"]},
    {"slug": "lucknow", "name": "Lucknow", "state": "Uttar Pradesh", "aliases": [],
     "pin": "226001", "areas": ["Gomti Nagar", "Hazratganj", "Aliganj", "Indira Nagar", "Alambagh"]},
    {"slug": "anand", "name": "Anand", "state": "Gujarat", "aliases": ["vallabh vidyanagar", "v v nagar", "karamsad"],
     "pin": "388001", "areas": ["Vallabh Vidyanagar", "Karamsad", "Bakrol"]},
    {"slug": "vadodara", "name": "Vadodara", "state": "Gujarat", "aliases": ["baroda"],
     "pin": "390001", "areas": ["Alkapuri", "Gotri", "Manjalpur", "Karelibaug", "Akota"]},
    {"slug": "surat", "name": "Surat", "state": "Gujarat", "aliases": [],
     "pin": "395003", "areas": ["Adajan", "Vesu", "Athwalines", "Varachha", "Pal"]},
    {"slug": "rajkot", "name": "Rajkot", "state": "Gujarat", "aliases": [],
     "pin": "360001", "areas": ["Kalawad Road", "Raiya Road", "University Road", "Mavdi", "Kotecha Chowk"]},
]

CITY_BY_SLUG = {c["slug"]: c for c in CITIES}


def city_match_names(city):
    """Lowercase spellings that count as this city in users.city."""
    names = [city["name"].lower()] + [a.lower() for a in city.get("aliases", [])]
    return list(dict.fromkeys(n.strip() for n in names if n.strip()))
