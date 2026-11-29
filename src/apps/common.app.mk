.DEFAULT_GOAL := msgfmt
.PHONY: msgfmt

# This Makefile is common to all applications in the Rescuezilla suite.
#
# It is intended to be executed *by the dpkg-buildpackage function*.
# The msgfmt target modifies the source tree.
# The install target uses an environment variable set by dpkg-buildpackage.

msgfmt:
	$(info * Convert *.po text-based GTK translations into *.mo.)
	for dir in ./usr/share/locale/*/LC_MESSAGES/; do \
	  echo "Converting language translation file: $$dir/$(APP_NAME).po" && \
	  msgfmt --output-file="$$dir/$(APP_NAME).mo" "$$dir/$(APP_NAME).po" \
            || (echo "Error: Unable to convert $$dir translation from text-based \
                      po format to binary mo format: $$?"; exit 1); \
	  rm $$dir/$(APP_NAME).po ; \
	done
	# SeekZilla: gettext never maps a Traditional Chinese locale (zh_TW, zh_HK, zh_MO) to the
	# zh_Hant directory -- both Python's gettext and glibc fall back from zh_TW to zh (Simplified).
	# Ship real copies of the zh_Hant catalog under the region-specific locale names. Real files,
	# not directory symlinks: /usr/share/locale/zh_TW is a directory owned by language-pack-zh-hant-base.
	if [ -f ./usr/share/locale/zh_Hant/LC_MESSAGES/$(APP_NAME).mo ]; then \
	  for loc in zh_TW zh_HK zh_MO; do \
	    echo "Copying zh_Hant translation to locale: $$loc" && \
	    mkdir --parents ./usr/share/locale/$$loc/LC_MESSAGES && \
	    cp ./usr/share/locale/zh_Hant/LC_MESSAGES/$(APP_NAME).mo ./usr/share/locale/$$loc/LC_MESSAGES/$(APP_NAME).mo \
	      || exit 1; \
	  done; \
	fi

install:
	rsync --archive --exclude "Makefile" --exclude "debian/" "./" "$$DESTDIR"

