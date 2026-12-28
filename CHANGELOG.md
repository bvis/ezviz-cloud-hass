# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.15.2] - unreleased

**No rush:** the DB1 and TY1 cameras play with encryption on, encryption passwords with lower-case letters are accepted and the live view no longer fails right after a view closes or stays stuck after a failed start, plus a debug line for cameras whose live view never shows a picture. Install it whenever it suits you.

### Added
- **A debug line for live streams that never show a frame (#61).** While no picture has come through, the debug log now shows the start of the bytes still waiting to be read, so a camera that sends its stream in another layout can be added. **Requests to EZVIZ:** none changed.
- **A repair when a saved code doesn't decrypt the camera's video.** It shows in *Settings → Repairs* with the camera's name and what to check, and goes away once the code is changed or the video can be read. Until now it was only a line in the log. **Requests to EZVIZ:** none changed.

### Fixed
- **The DB1 doorbell never showed video, and its correct verification code was refused (#71).** It sends H.264 with the start of every video unit encrypted too, where other cameras leave it readable. The live camera now finds out at the first keyframe which of the two a camera does, and decrypts the rest that way; this also makes the *Verification codes* form accept the code. Tested on a `CS-DB1-A0-1B3WPFR` with firmware V5.2.4 build 230404. Thanks @binkycode for the fix. **Requests to EZVIZ:** none changed.
- **The TY1 camera never showed video with encryption on, and its correct verification code was refused (#71).** It sends H.264 with one extra header byte in front of every video unit and encrypts the unit behind it, its own header included. That byte was taken for the start of the unit, so the wrong bytes were decrypted. It is now dropped, and the video decrypts like the DB1's. Tested on a `CS-TY1-R101-1G2WF` with firmware V5.3.8 build 260825. Thanks @binkycode for this one too. **Requests to EZVIZ:** none changed.
- **A video encryption password with lower-case letters was refused (#62).** The EZVIZ app lets you replace the label code with a password of 8 to 16 characters, upper and lower case. The *Verification codes* form turned it into capitals, so it never decrypted the video; the form now also says the password goes there. Label codes can still be typed in lower case. Thanks @ikuznetsoff for the fix. **Requests to EZVIZ:** none changed.
- **The cameras show a "no photo" picture instead of an error when no photo is saved.** Photos are deleted after the days set in the options, and with none left the *Last photo* and *Live* cameras answered the dashboard with an error. **Requests to EZVIZ:** none changed.
- **The card no longer writes the verification code to the browser console.** The player printed its settings there, the camera address with the code included, every time a live view started. It now only prints warnings and errors. **Requests to EZVIZ:** none changed.
- **Live video, photos and clips could fail right after a view closed.** The camera's stream takes a few seconds to close, and anything that asked for it in that moment got an error. It now waits and opens a new one. **Requests to EZVIZ:** none changed.
- **The live view of a camera set up through the EZVIZ integration's account could stay stuck until a reload.** It happened when that account was not loaded at the moment the view was opened: every later try waited for nothing. A try a minute later now opens the stream again. **Requests to EZVIZ:** none changed.
- **An EZVIZ token refused before its date no longer stops every camera.** They all failed until you reloaded the integration; now it asks EZVIZ for a token again and retries once. If EZVIZ rejects the AppKey and AppSecret themselves, Home Assistant asks for them again. **Requests to EZVIZ:** one new token and one retry, only when EZVIZ refuses the current token.
- **Coming back to a dashboard you left while the card was still connecting showed a black box.** The *Watch live* button is there again. **Requests to EZVIZ:** none changed.
- **Diagnostics no longer include camera names or whole serial numbers**, so the file is safer to attach to an issue. **Requests to EZVIZ:** none changed.
- **One less warning on recent Home Assistant versions** when a camera you deleted from your account is cleaned up. **Requests to EZVIZ:** none changed.

## [0.15.1] - 2026-12-13

**No rush:** the live camera keeps playing through the regular EZVIZ cuts. Install it whenever it suits you.

### Added
- The integration now tells the Marketplace it works through the cloud and covers cameras and doorbells, so it shows up in those filters.

### Fixed
- Live video no longer freezes for minutes when EZVIZ cuts the stream: it reopens by itself after about half a minute (#46). Thanks @magicmulder for tracking it down on an EP4 and @StefanBiacsics for testing.

## [0.15.0] - 2026-11-30

**No rush:** a second live camera for cameras with two lenses, and live video for cameras such as the EP4. Install it whenever it suits you.

### Added
- **Both lenses at once.** Cameras that send two lenses in one stream, such as the HB90, get a second live camera, *Live, other lens*, disabled by default. With *Video track* set to 1, the *Live* camera shows the first lens and the new one the second, so both fit on a dashboard together. They share the camera's single stream: watching both wakes the camera once. Requested by @StefanBiacsics (#37). **Requests to EZVIZ:** none extra.

### Fixed
- **Doorbells whose serial has a hyphen, such as the CPD5 (#50).** The integration failed to load with "Unsafe serial" as soon as the account had one of these, so no camera worked. Found and fixed by @ngiraldes.
- **Live video on cameras that send their stream as RTP, such as the EP4.** The *Live* camera got the video but showed nothing and kept dropping to unavailable, and photo and clip buttons failed the same way. The integration now reads that stream too, in H.265 or H.264, with or without a verification code. Confirmed on an EB8 4G by @mieledeldoge (#53); not yet on an EP4 (#46). **Requests to EZVIZ:** none changed.
- **A verification code saved for a camera whose video is not encrypted.** The video came out as noise, so the *Live* camera stayed unavailable and photos and clips failed. The integration now notices on the first picture, leaves the code out and says so once in the log. When a saved code doesn't fit an encrypted camera, the log now says that too, with where to fix it (#37, #52). **Requests to EZVIZ:** none extra.

## [0.14.0] - 2026-11-23

### Added
- **Pick the lens of a camera with more than one.** Each camera has a new *Channel* setting, disabled by default: enable it on the device page and set it to 2 to make the live camera, photos and clips show the second lens. It works on the EZVIZ app account and on an Open Platform app. Not yet confirmed on a dual-lens camera (#37). **Requests to EZVIZ:** none added; changing the channel closes the open stream, and the next viewer opens it again.
- **Pick the video track of a stream that carries two.** Some dual-lens cameras send both lenses in one stream, and the live camera then shows nothing or only the first. The new *Video track* setting, disabled by default, keeps only the track you choose: 1 or 2, with 0 leaving the stream as the camera sends it. Changing it closes the open stream, like *Channel*. Not yet confirmed on a dual-lens camera (#37). **Requests to EZVIZ:** none added.

### Changed
- The debug log says what each live stream carried (bytes, pictures, codec), also when it opened and showed nothing, and every ten seconds while it is open it lists each track inside the stream. It also carries what ffmpeg reports when it can't read the live video (#37). **Requests to EZVIZ:** none.

## [0.13.1] - 2026-11-11

### Security
- **The live camera's address no longer shows up in the Home Assistant log.** When a battery camera is asleep, Home Assistant logs "Error opening stream" with the address it tried, and that address carried the token that lets anyone watch the camera without logging in. The live camera now passes the token in a parameter Home Assistant hides in its log. Addresses already given to other apps (Frigate, go2rtc) keep working as they are. If you have shared a Home Assistant log from 0.12.0 or 0.13.0, use *Configure → Stream address for other apps → Make new addresses*. **Requests to EZVIZ:** none changed.
- **Only administrators can record from the card's player.** Any logged-in user could open a recording and upload a file to it, which then showed as the camera's last photo, and enough of them pushed the real recordings out. Since 0.12.0 the player only works for administrators, so nobody loses anything. The *Record clip* and *Capture photo* buttons work as before. **Requests to EZVIZ:** none changed.
- Diagnostics no longer include the EZVIZ account name on the EZVIZ app account.

### Changed
- **On the EZVIZ app account the card plays for every user**, not only administrators: there it shows the live camera and hands the browser no token or code. On an Open Platform app it stays administrators only. **Requests to EZVIZ:** none changed.

### Fixed
- **Setup retries when EZVIZ answers something unexpected.** A page that isn't the usual answer (a captive portal, an EZVIZ error page) left the integration in "Failed to set up" until a restart, and showed "Unknown error" when adding it. It now counts as "could not reach EZVIZ": setup retries on its own and the form says so. **Requests to EZVIZ:** the usual retries of a setup that could not connect, where there were none.
- The "EZVIZ rejected the AppKey/AppSecret" message of a failed setup is now translated.

## [0.13.0] - 2026-11-11

### Added
- **EZVIZ app account, no developer account needed.** Add the integration with *EZVIZ app account* and it uses the login of Home Assistant's built-in EZVIZ integration instead of an Open Platform app, so it keeps working after the Open Platform's 120-day free plan. The verification codes stay in this integration's options. Photos, clips, the live camera and the address for other apps work the same; the card shows the live camera, and its Record button saves a clip. An Open Platform entry switches with *Reconfigure* and keeps its codes, recordings and entities. **Requests to EZVIZ:** on this account, none at start (the camera list comes from the built-in integration); each stream asks for the stream resources, a stream token and the stream server, then opens one stream.

### Fixed
- **Keeps working when Home Assistant moves to pyezvizapi 2.** Photos, clips and the live camera use pyezvizapi to decrypt the video, and its 2.0 release moved that function. The integration now finds it in both versions, so it won't clash with the built-in EZVIZ integration when that one updates. **Requests to EZVIZ:** no change.

## [0.12.0] - 2026-11-05

### Added
- **Stream address for other apps.** *Configure → Stream address for other apps* shows each camera's live stream address, which apps that can't log in to Home Assistant, such as Frigate, can read. It no longer changes at every restart, and *Make new addresses* voids it. The README shows how to have Frigate read it only for a minute after a trigger. **Requests to EZVIZ:** the same as the live camera, while an app reads the address.

### Changed
- **The card only plays for administrators.** It needs the account's access token and the camera's code in the browser, and those let anyone watch the camera from outside Home Assistant, so the websocket commands that hand them out (and the camera list for the card editor) now refuse other users. They get a message on the card and watch through the live camera entity, which never sees either. **Requests to EZVIZ:** none changed.
- The card's player (ezuikit-js 9.0.23) and its decoders now ship with the integration and Home Assistant serves them, so the card no longer loads anything from jsDelivr. The integration download is about 19 MB bigger. When Home Assistant is on a local address, Chrome asks once to let it reach devices on your local network; allow it, or the player doesn't load. **Requests to EZVIZ:** none changed.

### Fixed
- A live camera address with a non-ASCII `token` gave a server error instead of "not found".

## [0.11.2] - 2026-10-26

### Fixed
- When the live camera entity got no picture from the camera, Home Assistant kept retrying the stream after the player was closed, until the next restart, and each retry woke the camera again. The integration now stops Home Assistant's stream when a camera gives no video, and waits a minute before opening that camera again. Opening the camera again starts a fresh stream. **Requests to EZVIZ:** fewer; a failed live view no longer reopens the stream on every retry (#24).

## [0.11.1] - 2026-10-25

### Fixed
- Live view never started on China (cn) accounts, and photo capture stopped at `10001 ezopen协议格式有误`: the `ezopen://` address always used the global host `open.ezviz.com`, which the China platform rejects. It now follows the account region (`open.ys7.com` for cn). Capture on cn may still fail later in the stream; that is tracked in #23. **Requests to EZVIZ:** none changed (#23).

## [0.11.0] - 2026-10-20

### Added
- **Re-authentication.** When EZVIZ rejects the AppKey or AppSecret, Home Assistant asks for the new secret instead of failing to load. **Requests to EZVIZ:** one token request when the form is submitted, same as setup.
- **Reconfigure.** *Reconfigure* on the integration changes the credentials or region without removing it. **Requests to EZVIZ:** one token request when the form is submitted.
- Every setup and options field has a help text.
- `quality_scale.yaml` with the status of each Home Assistant quality scale rule, and a README section on removing the integration.

### Changed
- The card's player runs in a sandboxed iframe with an origin of its own, and the player script is checked against its hash. **Requests to EZVIZ:** none changed.
- Errors shown in Home Assistant (button presses, setup) are translated. **Requests to EZVIZ:** none.
- Devices of cameras no longer in the EZVIZ account are removed at startup, and can be deleted by hand from the device page. **Requests to EZVIZ:** none; it uses the camera list setup already fetches.
- `pyezvizapi` is bounded below 2.

### Fixed
- The live view could give up with "No video from the camera after 60 s" while the player was still downloading its decoder from EZVIZ's static host, which can be very slow from Europe. The decoder now comes from jsDelivr with the player. **Requests to EZVIZ:** none added; the decoder download moves to jsDelivr.

## [0.10.1] - 2026-10-19

### Fixed
- 0.10.0 said the camera would share its device with the official EZVIZ integration. Home Assistant keeps devices per integration, so it didn't, and the device was left with the official integration's identifier. That identifier is removed when the integration starts. **Requests to EZVIZ:** none.

## [0.10.0] - 2026-10-19

### Added
- **Live camera entity.** Each camera gets a *Live* camera (`camera.<name>_live`) that plays in any camera card, in the iPhone app's notifications and in HomeKit or other bridges, through go2rtc or Home Assistant's HLS player. The video is the camera's own, not re-encoded. Its picture is the last saved photo, so a dashboard never wakes the camera. **Requests to EZVIZ:** one live address request plus the live stream while someone watches, and 20 seconds after.
- **Live view in the doorbell notification.** The blueprint takes an optional *Live camera*: the notification goes out right away, before the capture, and opening it on an iPhone plays the camera. **Requests to EZVIZ:** none extra; the capture and the live view share the stream.
- **Verification codes are checked when saved.** A code that doesn't decrypt the camera's video is refused; if the camera doesn't answer, the code is saved unchecked. **Requests to EZVIZ:** one live stream per code saved.
- README section on limitations.

### Changed
- The live camera, *Capture photo* and *Record clip* share one stream per camera: pressing a button while the camera is being watched, or opening the live view during a clip, no longer opens a second stream, which battery cameras refuse. A camera that doesn't answer isn't asked again for a minute. **Requests to EZVIZ:** the same number of live address requests per capture, fewer when captures and viewing overlap. The stream now stays open 20 seconds after its last reader, a photo or clip included, so a viewer arriving right after doesn't need a new one.

### Fixed
- Encrypted H.264 cameras: photos and clips were decrypted as if they were H.265.

## [0.9.0] - 2026-10-18

### Added
- **Recordings in the media browser.** *Media* gets an *EZVIZ Cloud* entry with a folder per camera, named like the camera, and its photos and clips newest first; clips show their photo as the thumbnail. The files stay where they were, so *My media → ezviz_cloud* still works. **Requests to EZVIZ:** none; it only reads the saved files.

## [0.8.0] - 2026-10-18

### Added
- **Capture by mode.** The camera's *Mode* gains a *Photo* option, and a new *Capture by mode* button does what the mode says: nothing in *View*, a photo in *Photo*, a clip in *Record*. Wire a doorbell to it once and switch the mode from another automation, for example to *Record* when nobody is home. The blueprint accepts it and skips the photo in the notification when nothing was captured. **Requests to EZVIZ:** none in *View*; otherwise the same as pressing *Capture photo* or *Record clip*.
- **Clip length per camera**, from 10 to 60 seconds (15 by default), for *Record clip*. **Requests to EZVIZ:** unchanged; the live stream stays open for the clip length plus about 3 seconds.

## [0.7.0] - 2026-10-17

### Added
- **Record a clip on demand, server-side.** Each camera now has a *Record clip* button next to *Capture photo*: it keeps the live stream open for 15 seconds and saves a video of about 12 seconds plus its photo, with no browser open. The video is copied into an MP4 without re-encoding (H.265 plays in Safari, Chrome and Edge). The capture blueprint accepts either button. **Requests to EZVIZ:** one live address request plus a 15-second live stream per press, the same as opening the card once.

### Fixed
- *Capture photo* could save an old image: the first couple of seconds of the stream are a picture without the camera's clock, and that was the one kept. Photos now come from the first live frame. **Requests to EZVIZ:** unchanged; the stream stays open 7 seconds instead of 4.

## [0.6.2] - 2026-10-17

### Added
- **Blueprint to capture a photo when something happens**, such as a doorbell relay, with an optional phone notification carrying the photo. Import it from the README. **Requests to EZVIZ:** the same as pressing *Capture photo*.

### Changed
- The README explains how to use *Capture photo*, where its photos end up and what to check when a capture fails.

## [0.6.1] - 2026-10-16

### Fixed
- *Capture photo* now works with H.264 cameras: the codec is read from the stream instead of assuming H.265.
- A capture can no longer hang: ffmpeg is stopped after 15 seconds and the press reports an error.
- A capture whose data ended mid-header failed with an unclear error; it now uses the frames it already has.
- A failed token request during a capture shows a normal error message.
- Pressing *Capture photo* again while a capture of the same camera is running is ignored instead of opening a second stream. **Requests to EZVIZ:** unchanged per capture; the ignored press sends none.

## [0.6.0] - 2026-10-16

### Added
- **Capture a photo on demand, server-side.** Each camera now has a *Capture photo* button that opens the live stream, keeps the first keyframe, decrypts it with pyezvizapi and saves it as the camera's last photo — with no browser open. Wire it to a doorbell relay or any automation to snapshot the visitor: the camera wakes itself when the stream opens, and the *Last photo* camera and *Last recording* sensor refresh as usual. Only the keyframe is used, so this is a still, not a video. **Requests to EZVIZ:** one live address request plus the live stream per press, the same as opening the card once; none while idle.

## [0.5.0] - 2026-10-13

### Changed
- **Requires Home Assistant 2026.10 or newer.** Schemas now use probatio, the validation library Home Assistant moved to in 2026.10, instead of voluptuous. Nothing changes in how the integration works. **Requests to EZVIZ:** none added.

## [0.4.1] - 2026-10-05

### Fixed
- **New cameras no longer need the integration to be reloaded by hand.** When the card editor or *Verification codes* lists a camera the integration has no device for yet, the account reloads and adds it. **Requests to EZVIZ:** a token and a camera list request, only when a new camera appears in a list you opened.
- **Old recordings no longer linger in *Last recording* and *Last photo*** after the daily cleanup deletes them. **Requests to EZVIZ:** none added.
- **A recording that reaches the 60 MB limit is no longer reported as failed** on the card: it is kept up to the limit and the *● Record* button comes back. **Requests to EZVIZ:** none added.
- **The same camera in two configured accounts** no longer creates duplicate entities: it stays with the first account that loads. **Requests to EZVIZ:** none added.
- **Uploads are checked before they are read**: chunks for an unknown session are refused straight away, and a body without a length stops being read past 8 MB. **Requests to EZVIZ:** none added.
- **Recording folders are created outside Home Assistant's event loop.** **Requests to EZVIZ:** none added.

## [0.4.0] - 2026-10-05

### Added
- **Recordings.** Each camera is now a device with a *Mode* select (*View* / *Record*), a *Last photo* camera and a *Last recording* sensor. In *Record* mode the card records the live view in the browser (720p) and uploads it to `media/ezviz_cloud/<serial>/`, together with a photo of its first frame. Recordings are deleted after a retention set in Configure (10 days and 100 per camera by default). **Requests to EZVIZ:** one camera list request each time the integration starts; recordings add none, since the video and the photo come from the stream the browser is already playing.

- **Stop and Record buttons on the card.** *Stop* ends the live view at any time; *● Record* / *■ Stop recording* start or end a recording during the live view, whatever the camera's mode. **Requests to EZVIZ:** none added.

### Changed
- **Configure is a menu** with *Verification codes* and *Recordings*, so changing the retention never touches the stored codes.
- **The integration is a hub** with one device per camera.
- **Diagnostics list the cameras** with their serial, name and recording mode. **Requests to EZVIZ:** none added.

## [0.3.1] - 2026-10-04

### Fixed
- **Player errors are translated.** EZVIZ's player only reports failures in English, so the card now recognises its messages (weak camera connection, camera offline, expired session, too many viewers, no permission, camera or service error) and shows them in the user's language. A message it doesn't know is still shown in English. **Requests to EZVIZ:** none added.

## [0.3.0] - 2026-10-04

### Added
- **Translations.** The card and the integration's setup and Configure dialogs are now available in English, Spanish, Catalan, French, German, Italian, Portuguese (Portugal and Brazil) and Dutch. The card follows the language of the Home Assistant user and falls back to English. Error messages that come from EZVIZ's player stay in English, because the player only has English and Chinese. **Requests to EZVIZ:** none added.

## [0.2.0] - 2026-10-04

### Added
- **Verification codes stored in the integration.** Configure on the integration lists the cameras of the account and saves each one's code, so it no longer has to be in the dashboard. A `code` on the card still works and takes precedence. **Requests to EZVIZ:** one camera list request each time the dialog opens.
- **Camera picker in the card editor.** The serial field is a dropdown with the account's cameras and says which encrypted ones have no stored code. **Requests to EZVIZ:** one camera list request each time the editor opens.
- **Diagnostics say which cameras have a stored code**, by serial only, never the code. **Requests to EZVIZ:** none added.

## [0.1.2] - 2026-10-04

### Added
- **Loading progress while the stream starts.** The card shows what it is doing (connecting, loading the decoder, waking the camera, starting the video) with a percentage until the first frame, instead of a black box for 10–15 seconds. **Requests to EZVIZ:** none added.

### Fixed
- **Player errors are shown on the card.** When the camera doesn't answer or the player fails to load, the card now says why and offers *Watch live* again; before, it stayed black until the 60-second limit. **Requests to EZVIZ:** none added.

## [0.1.1] - 2026-10-04

### Fixed
- **The card no longer overlaps the card below it in sections views.** It asked for a fixed height of 5 rows, shorter than its title plus the 16:9 video, so the next card covered the bottom of the stream. It now takes the height it needs, and the video follows the card's rounded corners. **Requests to EZVIZ:** none added.

## [0.1.0] - 2026-10-04

First release: live view of EZVIZ cameras through the EZVIZ Open Platform, including battery cameras with no RTSP and cameras with video encryption on.

### Added
- **Config flow for an EZVIZ Open Platform app.** Pick the region and paste the AppKey and AppSecret; they are checked before the entry is created. **Requests to EZVIZ:** one token request.
- **Live view card, served by the integration.** `custom:ezviz-cloud-live-card` plays a camera with EZVIZ's web player after you press *Watch live*, wakes battery cameras and decrypts the stream with the verification code. It stops after 60 seconds or when you leave the view. **Requests to EZVIZ:** one token request when a stream starts and the token has less than a day left.
- **Diagnostics** with the region and token expiry, credentials redacted.
