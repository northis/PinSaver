- Faces are now found in the container itself, in the same pass that tags a new pin, so a saved
  pin is matched by its people straight away; the models download into the archive on first use.
- The container checks the archive at start: pins without tags or without faces are queued, and
  faces are grouped back into people, so an archive tagged before faces were switched on
  fills itself in.
- Similar pins rank by the people on the picture first: a redraw or another photo of the same
  person comes up before anything that merely matches the tags, and a group photo counts when
  one of its faces is the person you opened.
- Similar pins scroll endlessly in pages of 50, like the gallery, and the lightbox walks the
  whole list, loading the next page as it goes.
- Clicking a similar pin in the lightbox shows that pin, not the one the page was opened at.
- The sort buttons leave the pin page for the gallery in the chosen order, and a pin link
  returns to the gallery it was opened from, not the default one.
- Similar cards no longer overlap while their pictures load, the big picture no longer flashes
  at full size when the page opens, and the grid re-flows on resize and narrow screens.
