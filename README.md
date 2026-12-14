# televizia-epg

ერთიანი EPG: `epg_build.py` ჩამოტვირთავს `sources.txt`-ში ჩამოთვლილ წყაროებს, ტოვებს მხოლოდ საიტის არხებს
(secret `EPG_CHANNELS_URL`) და აქვეყნებს `epg.xml.gz`-ს Release "EPG"-ზე. ანგარიში — `report.txt` იმავე Release-ზე.

ახალი წყაროს დასამატებლად `sources.txt`-ში ახალი ხაზი ჩაწერეთ და Actions → EPG → Run workflow.
