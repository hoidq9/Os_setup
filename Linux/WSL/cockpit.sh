touch /etc/cockpit/allowed
if ! grep -q "$USER" /etc/cockpit/allowed; then
	echo "$USER" >>/etc/cockpit/allowed
fi
chown root:root /etc/cockpit/allowed
chmod 600 /etc/cockpit/allowed

file=/etc/pam.d/cockpit

pam1='auth [success=done default=ignore] pam_listfile.so item=user sense=allow file=/etc/cockpit/allowed onerr=fail'
pam2='auth required pam_deny.so'

for line in "$pam2" "$pam1"; do
	if ! grep -Fxq "$line" "$file"; then
		sed -i "1i $line" "$file"
	fi
done
